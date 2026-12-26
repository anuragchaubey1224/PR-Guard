# Runbook

Every procedure here assumes `cd /opt/prguard` and uses this shorthand:

```sh
dc() { docker compose --env-file .env --env-file .env.images "$@"; }
psql() { dc exec -T postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" "$@"; }
```

Read [SECURITY.md](SECURITY.md) for the host checklist and [README.md](README.md) for deploys
and rollback.

---

## A pull request got no comment

The first question is always *where it stopped*, and there are only four places. Ask in this
order; each query rules out everything before it.

```sh
# 1. Did the delivery arrive at all? If not, the problem is GitHub's webhook settings or the
#    certificate -- check the App's "Recent Deliveries" page, not this host.
psql -c "SELECT id, state, created_at FROM pr_jobs ORDER BY created_at DESC LIMIT 5;"

# 2. Did the outbox hand it to the queue?
psql -c "SELECT state, count(*) FROM outbox_events GROUP BY 1;"

# 3. Is a worker alive, and is its dispatcher running?
psql -c "SELECT worker_name, dispatcher_alive, last_seen_at FROM worker_heartbeats;"

# 4. What did the run say?
dc logs --tail 200 worker | grep -E '"job_id":"<the id>"'
```

| State it is stuck in | What it means | What to do |
|---|---|---|
| `accepted` | The outbox row was committed; the dispatcher has not claimed it | Check 3. A dead dispatcher with a live worker is the case `dispatcher_alive` exists for |
| `queued` | ARQ has it; no worker picked it up | `dc restart worker`. The job is in Redis and in the database; neither is lost |
| `running` past its deadline | The worker that owned it was killed | Below |
| `failed_infra` | It ran and could not finish | `dc logs worker` says which dependency. It will not retry on its own once terminal |

## A job is stuck in `running`

A job past its deadline that is still `running` means the worker that owned it neither
published nor stopped — it was killed, or the host rebooted under it. The worker's heartbeat
reports this every interval as `queue.stuck_past_deadline`.

```sh
psql -c "SELECT id, repository_full_name, pr_number, deadline_at
         FROM pr_jobs WHERE state = 'running' AND deadline_at < now();"
```

Nothing recovers it automatically, and that is deliberate: a second worker taking over a job
whose container may still be running is how one container becomes two. The procedure is:

```sh
# 1. Make sure nothing is still running for it.
docker ps --filter "label=prguard.job_id=<id>"
docker rm -f <container>            # only if one is there

# 2. Mark it failed, honestly, with a row saying why.
psql <<'SQL'
BEGIN;
INSERT INTO audit_events (id, job_id, event_type, payload, created_at)
VALUES (gen_random_uuid(), '<id>', 'operator_marked_failed',
        '{"reason": "worker died mid-run; recovered by hand"}'::jsonb, now());
UPDATE pr_jobs SET state = 'failed_infra', finished_at = now(), updated_at = now()
WHERE id = '<id>' AND state = 'running';
COMMIT;
SQL
```

Do not set it to `succeeded`. No review happened, and the state is what every later query
believes.

## Replaying a dead-lettered delivery

An outbox event that failed its attempt budget is `dead_letter`. It is never retried on its
own — a row that has failed five times usually fails a sixth, and a dispatcher that kept
trying would spend every pass on it.

```sh
psql -c "SELECT id, job_id, attempts, last_error FROM outbox_events
         WHERE state = 'dead_letter' ORDER BY created_at DESC;"
```

Read `last_error` first. If it names something now fixed (Redis was down, the queue was full):

```sh
# Back to pending, due now, attempts reset. The worker is idempotent: a job that did run is
# caught by the "already finished" guard, so replaying one that half-ran is safe.
psql <<'SQL'
UPDATE outbox_events
   SET state = 'pending', attempts = 0, next_attempt_at = now(), last_error = NULL
 WHERE id = '<event id>';
SQL
```

If the job it points at is already terminal, there is nothing to replay — delete the event or
leave it; the retention pass removes it in thirty days either way.

## Containers are left behind

The janitor sweeps every interval and on startup. If containers are accumulating, the janitor
is the thing to check, not the containers.

```sh
docker ps -a --filter "label=prguard.owner=prguard"
dc logs worker | grep -i janitor | tail -20
```

A janitor that is not logging at all means the worker's background tasks died; `dc restart
worker` restarts them and sweeps immediately, which is why the sweep runs at startup. A
janitor logging "Docker is unreachable" means the socket mount is wrong — check that the
worker still has `/var/run/docker.sock` and that nothing has changed its group.

To clear them by hand, with no grace period:

```sh
docker rm -f $(docker ps -aq --filter "label=prguard.owner=prguard")
```

## Rotating the webhook secret

GitHub signs with one secret at a time, so there is a window. Do it in this order and the
window is the length of one `up -d`:

1. Generate: `openssl rand -hex 32`.
2. Set it in the App's webhook settings **first**. Deliveries now arrive with the new
   signature and this host rejects them with 401 — GitHub retries, so they are not lost.
3. Edit `PRGUARD_GITHUB_WEBHOOK_SECRET` in `.env`, then `dc up -d api`.
4. Redeliver the failed ones from the App's "Recent Deliveries" page, or wait for GitHub's
   own retries.

`dc up -d api` rather than `restart`: the secret is read at startup from the environment, and
`restart` reuses the container's existing environment.

## Rotating the App's private key

1. Generate a new key in the App's settings. **Both keys work** until you delete the old one,
   which is what makes this one safe to do in either order.
2. Write it to the path `PRGUARD_GITHUB_APP_PRIVATE_KEY_PATH` names, `0600`, root-owned.
3. `dc up -d api worker`.
4. Confirm a token can be minted — the next job does it, or:
   `dc logs worker | grep "installation token"`.
5. Delete the old key in GitHub's settings.

## The model budget is exhausted

Three different limits produce three different messages, and they are fixed differently.

```sh
dc logs worker | grep llm.budget_exhausted | tail -20
```

| `kind` in the log | Limit | Setting |
|---|---|---|
| `calls` | Per job | `PRGUARD_LLM_MAX_CALLS_PER_JOB` (12) |
| `input_tokens` | Per job | `PRGUARD_LLM_MAX_INPUT_TOKENS_PER_JOB` (120,000) |
| — the daily ledger refuses first — | Per day, across every job | `PRGUARD_LLM_MAX_TOKENS_PER_DAY` (2,000,000) |

A per-job breach on one pull request is usually a pull request with an enormous diff, and the
right response is nothing: the report says it was refused, which is true.

A daily breach stops every review until midnight UTC. Check what spent it before raising it:

```sh
psql -c "SELECT model, sum(prompt_tokens + completion_tokens) AS tokens, count(*) AS calls
         FROM agent_runs WHERE created_at > date_trunc('day', now() AT TIME ZONE 'UTC')
         GROUP BY 1;"
```

A day's worth of normal traffic that reaches two million tokens is a loop somewhere, not a
budget that is too small.

## PostgreSQL or Redis will not start

```sh
dc ps
dc logs --tail 50 postgres redis
free -m
```

Almost always memory. The limits in the compose file are shares of a 1 GB host, and a host
that has acquired something else — a second stack, a forgotten container — no longer has room
for them. `docker stats --no-stream` shows who actually has it.

A PostgreSQL that starts and then exits usually cannot read
`deploy/postgres/postgresql.conf`: check the file is there after an `rsync` and that the
mount in `dc config` points at it.

## Everything is down

```sh
dc down                  # containers only; the named volumes keep the database
dc pull --quiet
dc run --rm migrate      # idempotent: it is a no-op when the schema is current
dc up -d
curl --fail http://127.0.0.1/health/ready
deploy/smoke.sh          # a signed delivery, end to end
```

If the smoke test still fails, roll back to the previous digest — the procedure is in
[README.md](README.md#rollback), and it does not need this stack to be healthy first.
