# Deploying and rolling back

Everything here runs on one host. The images are built by `.github/workflows/deploy.yml` and
pushed to the registry; the host only ever pulls.

## What lives where

| Path on the host | What it is | Written by |
|---|---|---|
| `/opt/prguard/docker-compose.yml` | The deployment | `rsync`, every deploy |
| `/opt/prguard/deploy/` | nginx, PostgreSQL and Redis configuration | `rsync`, every deploy |
| `/opt/prguard/.env` | Every credential that is a value | **A person, once. Never by a deploy.** |
| `/opt/prguard/secrets/github-app.pem` | The one credential that is a file | **A person, once. Never by a deploy.** |
| `/opt/prguard/.env.images` | The two image digests now running | The deploy, every time |
| `/opt/prguard/deploy/nginx/tls/` | The certificate and key | certbot |

The split between `.env` and `.env.images` is the point: a deployment writes only the second,
so no failure of this pipeline can overwrite the host's secrets. Both are passed to every
`docker compose` invocation, in that order.

## First run on a fresh host

```sh
sudo deploy/host/prepare-host.sh     # swap, sysctl, docker log caps, maintenance cron

# Then, by hand, once:
#   /opt/prguard/.env                      from .env.example
#   /opt/prguard/secrets/github-app.pem    the GitHub App's private key
#   a certificate, via certbot
sudo install -d -m 700 /opt/prguard/secrets
sudo install -m 600 /path/to/downloaded.pem /opt/prguard/secrets/github-app.pem
```

Both live at the top of `/opt/prguard`, not under `deploy/`. The deploy sends `deploy/` with
`rsync --delete`, so anything placed inside it that is not in the repository is removed on the
next deployment -- and neither of these is ever in the repository.

`prepare-host.sh` is idempotent and is meant to be re-run after a rebuild or a kernel upgrade.

## Rollback

A rollback is a deploy of an older digest. Nothing special happens, which is the reason the
digests are recorded at all.

```sh
cd /opt/prguard

# 1. What is running now, and what ran before it.
cat .env.images
docker compose --env-file .env --env-file .env.images images

# 2. Point at the previous digest. Take it from the step summary of the deployment that
#    put it there, or from the registry.
cat > .env.images <<'EOF'
PRGUARD_IMAGE=ghcr.io/<owner>/<repo>/control@sha256:<previous>
PRGUARD_SANDBOX_IMAGE=ghcr.io/<owner>/<repo>/sandbox@sha256:<previous>
EOF

# 3. Bring it back up. No `migrate` step: see below.
docker compose --env-file .env --env-file .env.images pull --quiet
docker compose --env-file .env --env-file .env.images up -d --remove-orphans
curl --fail --silent http://127.0.0.1/health/ready
```

### The schema is the part that does not roll back

`docker compose up` with an older image does not undo a migration, and it should not try to.
Alembic's `downgrade` exists, but running it on a live database to recover from a bad deploy
is how one incident becomes two.

Migrations in this project are written to be **backward compatible with the release before
them**: a column is added nullable, is backfilled, and only becomes non-nullable in a later
release; a column is stopped being read in one release and dropped in a later one. That is
what makes the rollback above safe, and it is a constraint on writing migrations, not a
property of Alembic.

If a migration has to be undone, the order is: stop the worker (so nothing is writing),
`alembic downgrade -1` through the one-shot service, then deploy the older digest.

```sh
docker compose --env-file .env --env-file .env.images stop worker
docker compose --env-file .env --env-file .env.images run --rm migrate alembic downgrade -1
```

### What a rollback does to jobs in flight

Nothing is lost. A job that was running when the worker stopped is still `running` in the
database with a deadline in the past; the next worker to start finds it, and the janitor
removes whatever container it left behind. A job whose outbox row was never dispatched is
picked up by the dispatcher's next pass. The queue in Redis can be discarded entirely --
PostgreSQL is the record, and the dispatcher rebuilds from it.

## Checking a deployment by hand

```sh
docker compose --env-file .env --env-file .env.images ps
curl --fail --silent http://127.0.0.1/health/ready | python3 -m json.tool
docker compose --env-file .env --env-file .env.images logs --tail 100 worker
free -m                              # against the §4 budget: ~705 MB control plane
docker ps --filter label=prguard.owner=prguard   # sandboxes; should be empty between jobs
```

## Measured cost

§4 of the design budgeted this host from estimates made before any of it existed. These are
measurements, from `tests/docker/test_soak.py`:

```sh
PRGUARD_SOAK=1 uv run pytest tests/docker/test_soak.py -m docker -s
```

Ten reviews in a row, alternating a passing suite with a failing-then-repaired one, against a
real PostgreSQL and a real Docker daemon with the model and GitHub replaced by scripts.

| What | Measured | §4's estimate |
|---|---:|---:|
| Review with a passing suite (median) | 2.3 s | — |
| Review with a verified repair (median) | 4.6 s | — |
| Slowest of ten | 5.0 s | — |
| Worker process, peak resident | 177 MiB | 120 MB idle |
| Resident growth over eight settled runs | 0.0 MiB | — |
| Containers left after ten runs | 0 | 0 |
| Workspace directories left after ten runs | 0 | 0 |
| File descriptors, once settled | flat at 104 | — |

Two things the table does not say, and both matter:

**The 177 MiB is not the worker's deployment footprint.** It is the peak resident set of a
*pytest* process that also holds the test harness, the fixtures and a second database pool.
The compose file gives the worker 160 MB, and the figure to check against that is the
container's own, from `docker stats` on the host — not this one. What this number does
establish is the shape: the agent graph, the Docker client and one sandbox's worth of
captured output fit in something under 200 MiB, and that is the part §4's 120 MB estimate
understated.

**The durations are from a developer's machine, not the host.** arm64, local SSD, an idle
CPU. The deployment host is a shared amd64 instance; expect these to be slower there, and
expect the dependency stage -- which this soak replaces with an empty tree -- to dominate any
real pull request that declares dependencies.

What the soak does establish without qualification is the part that no amount of host
difference changes: nothing grows. Zero resident growth across eight settled runs, zero
containers, zero directories, flat descriptors. A per-job leak of any size would show in that
series regardless of the architecture it ran on.
