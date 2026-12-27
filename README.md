# PRGuard

An autonomous pull-request reviewer that also tries to fix what it finds. When a pull request
opens, PRGuard runs the repository's test suite in an isolated container, and if the suite
fails it asks a model for a patch, applies that patch to a copy, and runs the suite again. It
posts one comment saying what happened.

**[See how it works →](https://anuragchaubey1224.github.io/PR-Guard/)** — one review walked
through stage by stage, with the architecture and the measured numbers.

**It never commits, pushes, merges, approves, or changes a branch.** There is no code path in
this repository that can. A proposed fix reaches a human as a diff in a comment, verified or
not, and the comment says which.

---

## What a review actually produces

```
PRGuard: tests passed after a verified fix

The suite failed on `test_totals` with an off-by-one in `sum_line_items`.
The proposed change below was applied to a copy and the full suite passed.

  --- a/billing/totals.py
  +++ b/billing/totals.py
  @@ -14,7 +14,7 @@
  -    return sum(values) - 1
  +    return sum(values)

Attempt 1 of 3 · suite: 41 passed · PRGuard does not push; apply this yourself if you agree.
```

Three things that comment will never say:

- **That a fix works when it was not run.** A patch that could not be verified is reported as
  unverified, in those words. The state machine has a terminal state for it.
- **That it reviewed a fork's code.** Pull requests from forks are skipped before anything
  runs, because running a fork's tests on a host that holds credentials is the whole attack.
- **Something a repository told it to say.** Everything from the pull request reaches the
  model inside a fence it cannot close, and everything the model writes is stripped of live
  mentions, cross-references, and HTML before it is posted.

## How it fits together

```
GitHub ──webhook──▶ FastAPI ──▶ PostgreSQL (transactional outbox)
                                      │
                                      ▼
                                   Redis/ARQ
                                      │
                                      ▼
                        worker ──▶ Docker sandbox (--network none)
                          │              ▲
                          │              │ tests run here, nothing else
                          ▼
                     LangGraph agents ──▶ one PR comment
```

The webhook handler verifies an HMAC over the raw request body, writes the job and its
outbox event in **one transaction**, and returns 202. Nothing is enqueued by the request
itself: a dispatcher claims outbox rows and hands them to the queue, so a crash between
"accepted" and "queued" loses nothing. The worker is the only component that touches Docker,
and the sandbox it starts has no network, no capabilities, a read-only root, and a memory cap
it cannot escape into swap.

More detail: [deploy/README.md](deploy/README.md) for the deployment,
[deploy/RUNBOOK.md](deploy/RUNBOOK.md) for operating it,
[deploy/SECURITY.md](deploy/SECURITY.md) for the host.

## Getting a test suite to pass

Everything below runs with no credentials, no GitHub App, and no model key.

```sh
git clone https://github.com/<your-fork>/PR-Guard && cd PR-Guard

# Python 3.12 and uv. If you do not have uv:
#   curl -LsSf https://astral.sh/uv/install.sh | sh
make install          # uv sync --locked

make test             # the unit tier: ~1,470 tests, no services needed
```

That is the whole first run. `make test` touches no network, no database and no Docker. On
a developer's laptop it takes about twenty seconds, most of which is the first import. If it
passes, your environment is correct.

The other two tiers need something running:

```sh
make services-up      # PostgreSQL and Redis, from docker-compose.test.yml
make test-integration # ~117 tests against a real database
make services-down

make sandbox-image    # builds the sandbox image (a few minutes, once)
make test-docker      # ~28 tests that start real containers
```

`make check` runs lint, types and the unit tier — the same three things CI runs first.

### Configuration

`cp .env.example .env` and fill in the blanks. Every value is documented in that file;
nothing in this repository reads a credential from anywhere else. The unit tier does not need
`.env` at all.

## How this repository is tested

Three tiers, by what they need rather than by what they are called:

| Tier | Needs | Count | Time |
|---|---|---:|---:|
| `unit` | nothing | ~1,470 | ~13 s |
| `integration` | PostgreSQL | ~117 | ~13 s |
| `docker` | PostgreSQL + Docker | ~28 | ~56 s |

Two conventions worth knowing before you add a test:

**A guard is proved by breaking it.** Every test that protects something load-bearing — the
signature check, the sandbox flags, the patch validator, the container cleanup — was verified
by injecting the violation it describes and confirming the exact test failed. A guard that has
never failed is a guard nobody has checked.

**The tests assert about the real thing.** The packaging tests parse the actual `Dockerfile`
and `docker-compose.yml`. The runbook tests execute the runbook's SQL against a migrated
schema. The soak test counts real containers. Nothing in this suite asserts about a copy of
the configuration kept in a fixture, because a copy drifts and then passes forever.

## What it costs to run

Measured, not estimated — see [deploy/README.md](deploy/README.md#measured-cost) for the
method and the caveats:

| | |
|---|---:|
| Review with a passing suite | ~2.3 s |
| Review with a verified repair | ~4.6 s |
| Containers left behind after ten runs | 0 |
| Resident growth across a ten-run soak | 0 MiB |

It is designed for a 1 GB host, which is the constraint most of its decisions come from: one
sandbox container at a time, a queue in Redis rather than a broker, metrics as structured log
records rather than a Prometheus process.

## The project page

[anuragchaubey1224.github.io/PR-Guard](https://anuragchaubey1224.github.io/PR-Guard/) is a static
page built from `frontend/` and deployed by GitHub Actions. It holds no credentials, calls no API
and reads no database — it is a walkthrough, not a dashboard, so it keeps working whether or not
anything is deployed.

Its claims are checked against this repository by `tests/unit/test_site_claims.py`: every test
file it names, every state it draws, every `mem_limit` it quotes and every test count it gives.

```sh
cd frontend && npm install && npm run dev
```

## Status

Every phase of the plan is implemented and tested. What has **not** happened: no deployment to
a real host, so the figures above come from a developer's machine and the deployment path has
been verified by building the image, validating the compose and nginx configuration, and
reading the smoke script — not by running it against a live GitHub App.

## Licence

[MIT](LICENSE). Use it, fork it, build on it — keep the copyright notice.

One thing the licence does not cover: this repository has never run against a production
repository or a real deployment host, so treat it as a reference implementation rather than
something to point at your main branch unreviewed.
