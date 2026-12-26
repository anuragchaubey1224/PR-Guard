# The control plane: one image, two processes.
#
# The API and the worker share a filesystem and differ only in their command. One image rather
# than two because they share every dependency but `fastapi` and `docker`, and a second image
# would double the pull, the scanning surface and the number of things that can drift apart
# while appearing to be the same build.
#
# What keeps that from costing memory is not the image: §4's budget is held by the import
# hygiene test, which asserts the API process never imports `docker`, `langgraph` or the agent
# code and the worker never imports `fastapi`. The image carries both; neither process pays
# for the other's.
#
# Pinned by digest, like the sandbox image and for the same reason. `python:3.12-slim` is
# republished, and a control plane whose base moves under it turns "the deploy broke" into a
# question nobody can answer from the repository.
ARG BASE_IMAGE=python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76


# ---------------------------------------------------------------------- builder ---
FROM ${BASE_IMAGE} AS builder

# uv by digest too. It writes the environment this image runs, so a changed uv is a changed
# build, and a tag would let that happen silently.
COPY --from=ghcr.io/astral-sh/uv:0.11.15@sha256:e590846f4776907b254ac0f44b5b380347af5d90d668138ca7938d1b0c2f98d3 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_NO_CACHE=1

WORKDIR /srv

# The lockfile alone first, so the dependency layer is reused whenever only application code
# changed -- which is nearly every deploy.
COPY pyproject.toml uv.lock ./

# `--frozen` is the point of this line: it fails if the lockfile disagrees with pyproject
# instead of quietly resolving something new. A build that may resolve differently from the
# one that was tested is not a build of the thing that was tested.
#
# `--no-install-project` because the project itself is copied in below; installing it here
# would invalidate this layer on every source change.
RUN uv sync --frozen --no-dev --no-install-project

COPY app ./app
COPY alembic ./alembic
COPY alembic.ini ./
COPY README.md ./

RUN uv sync --frozen --no-dev --no-editable


# ---------------------------------------------------------------------- runtime ---
FROM ${BASE_IMAGE} AS runtime

# A fixed, high, system UID, as in the sandbox image. Nothing in this image is ever written
# to by the application except the workspace volume, which the compose file owns.
RUN groupadd --system --gid 10002 prguard \
 && useradd --system --uid 10002 --gid 10002 --no-create-home --home-dir /nonexistent prguard

# `git` is the worker's only runtime dependency outside Python: checkouts shell out to it.
# `curl` is the healthcheck's. Both are installed, not vendored, so security updates arrive
# through the base image rather than through this file.
RUN apt-get update \
 && apt-get install --no-install-recommends --yes git ca-certificates curl \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /srv

# The virtual environment and the source, owned by root and readable by everyone. The process
# user owns nothing it runs: a compromised worker cannot rewrite its own code.
COPY --from=builder --chown=root:root /srv/.venv /srv/.venv
COPY --from=builder --chown=root:root /srv/app /srv/app
COPY --from=builder --chown=root:root /srv/alembic /srv/alembic
COPY --from=builder --chown=root:root /srv/alembic.ini /srv/alembic.ini

ENV PATH="/srv/.venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONFAULTHANDLER=1 \
    PRGUARD_WORKSPACE_ROOT=/var/lib/prguard/workspaces

# Created here and owned by the process user, because it is the one path the application
# writes. The compose file mounts a named volume over it; this line is what makes the image
# work without one.
RUN install -d -o prguard -g prguard -m 0750 /var/lib/prguard/workspaces

USER prguard

# No secret is baked in, and none can be: every credential arrives through the environment at
# run time, and `.dockerignore` keeps `.env`, `*.pem` and `*.key` out of the build context
# entirely. A build that could not read them cannot leak them.
EXPOSE 8000

# Against the API's own readiness endpoint, which checks the database and Redis rather than
# answering from the process. A container that is running but cannot reach its dependencies
# is not ready, and a healthcheck that said otherwise would be worse than none.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD curl --fail --silent --show-error http://127.0.0.1:8000/health/ready || exit 1

# The API by default; the worker overrides it in the compose file. One worker process and no
# reload, per §4 -- uvicorn's defaults would fork per core and spend the budget three times.
#
# `--factory`, because there is no module-level `app`: the application is built from settings,
# and a module-level instance would read configuration at import time -- which is also what
# makes it impossible to build a second one in a test.
CMD ["uvicorn", "--factory", "app.main:create_app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--no-access-log"]
