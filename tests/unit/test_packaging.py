"""What the images promise, asserted against the files that build them.

A Dockerfile is configuration that nobody reviews twice. These are the properties whose loss
would not fail any other test and would not be visible in a running system until it mattered:
a floating base image, a root process, a credential in a layer.

Read as text rather than built, so the whole file runs in the fast tier. The docker tier
builds the image and checks the result.
"""

import re
from pathlib import Path, PurePosixPath
from typing import Any

import pytest
import yaml

from app.core.config import Settings
from tests.conftest import PROJECT_ROOT

pytestmark = pytest.mark.unit

CONTROL_PLANE = PROJECT_ROOT / "Dockerfile"
SANDBOX = PROJECT_ROOT / "app" / "sandbox" / "Dockerfile.sandbox"
DOCKERIGNORE = PROJECT_ROOT / ".dockerignore"

DIGEST = re.compile(r"@sha256:[0-9a-f]{64}")
FROM_LINE = re.compile(r"^FROM\s+(\S+)", re.MULTILINE)
COPY_FROM = re.compile(r"^COPY\s+--from=(\S+)", re.MULTILINE)
ARG_DEFAULT = re.compile(r"^ARG\s+\w+=(\S+)", re.MULTILINE)
STAGE_NAME = re.compile(r"^FROM\s+\S+\s+AS\s+(\S+)", re.MULTILINE | re.IGNORECASE)


def dockerfiles() -> list[Path]:
    return [CONTROL_PLANE, SANDBOX]


@pytest.mark.parametrize("path", dockerfiles(), ids=lambda p: p.name)
class TestNothingFloats:
    """Every image this project builds on is named by digest.

    A tag is a pointer somebody else can move. `python:3.12-slim` is republished, and a base
    that changes under a deploy turns every question about a regression into one that cannot
    be answered from the repository -- and in the sandbox's case, it changes the CPython ABI
    the wheels were built against.
    """

    def test_every_base_image_is_pinned(self, path: Path) -> None:
        text = path.read_text()
        # A stage name is not an image: `FROM common AS runtime` refers to this same file.
        # Gathered rather than hard-coded, so a new stage needs no edit here.
        stages = {name.lower() for name in STAGE_NAME.findall(text)}
        references = [
            reference
            for reference in FROM_LINE.findall(text) + COPY_FROM.findall(text)
            if not reference.startswith("${") and reference.lower() not in stages
        ]
        references += ARG_DEFAULT.findall(text)

        assert references, f"{path.name} names no image at all"
        for reference in references:
            assert DIGEST.search(reference), f"{path.name} uses a floating reference: {reference}"

    def test_a_digest_is_never_a_bare_tag(self, path: Path) -> None:
        """A digest with no tag beside it is legal and unreadable.

        The tag is what tells a person which version they are looking at; the digest is what
        tells the daemon. Both, always, so an upgrade is a diff somebody can read.
        """
        for reference in DIGEST.split(path.read_text()):
            if reference.rstrip().endswith(("python", "uv")):
                pytest.fail(f"{path.name} pins a digest with no version tag")


class TestTheControlPlaneRunsAsNobody:
    def test_it_drops_to_a_non_root_user(self) -> None:
        text = CONTROL_PLANE.read_text()
        users = re.findall(r"^USER\s+(\S+)", text, re.MULTILINE)

        assert users, "the control plane image never leaves root"
        assert users[-1] not in {"root", "0"}

    def test_the_process_user_owns_none_of_its_own_code(self) -> None:
        """A compromised worker cannot rewrite the code it runs next.

        Every `COPY` into the runtime stage is owned by root, and the one directory the
        application writes is created separately. Ownership is the only thing standing
        between a bug in the agent and a persistent one.
        """
        runtime = CONTROL_PLANE.read_text().split("AS runtime", 1)[1]
        copies = re.findall(r"^COPY --from=builder\s+(--chown=\S+)?", runtime, re.MULTILINE)

        assert copies, "the runtime stage copies nothing from the builder"
        for chown in copies:
            assert chown == "--chown=root:root", f"a runtime copy is not root-owned: {chown!r}"

    def test_the_user_is_created_as_a_system_account(self) -> None:
        text = CONTROL_PLANE.read_text()
        assert "--system" in text
        assert re.search(r"--uid\s+100\d\d", text), "the uid is not a fixed high one"


class TestNoCredentialCanEnterALayer:
    """Not "we do not copy secrets" -- "a secret could not be read if we tried".

    The build context excludes them, so even a `COPY . .` added later by somebody in a hurry
    cannot pick one up. That is a property of `.dockerignore`, which is why it is tested here
    rather than left as a comment in the Dockerfile.
    """

    @pytest.mark.parametrize("pattern", [".env", ".env.*", "*.pem", "*.key"])
    def test_the_build_context_excludes_it(self, pattern: str) -> None:
        lines = {line.strip() for line in DOCKERIGNORE.read_text().splitlines()}
        assert pattern in lines

    def test_no_dockerfile_copies_a_whole_directory_blindly(self) -> None:
        """`COPY . .` would make the exclusions the only thing standing between a build and
        a leaked key. The images name what they need instead."""
        for path in dockerfiles():
            for line in path.read_text().splitlines():
                stripped = line.strip()
                if stripped.startswith("COPY") and "--from=" not in stripped:
                    sources = stripped.split()[1:-1]
                    assert "." not in sources, f"{path.name} copies the whole context"

    def test_no_secret_is_named_in_a_build_argument(self) -> None:
        """A build argument is visible in the image's history forever."""
        for path in dockerfiles():
            for name in re.findall(r"^ARG\s+(\w+)", path.read_text(), re.MULTILINE):
                lowered = name.lower()
                assert not any(
                    word in lowered for word in ("secret", "token", "key", "password")
                ), f"{path.name} takes {name} as a build argument"


class TestTheDependenciesAreTheOnesThatWereTested:
    def test_the_lockfile_is_honoured_rather_than_resolved(self) -> None:
        """`--frozen` fails when the lockfile disagrees with `pyproject.toml`.

        Without it, a build whose lockfile is stale resolves something new and ships a
        dependency set that was never run against the test suite -- while reporting success.
        """
        syncs = [line for line in CONTROL_PLANE.read_text().splitlines() if "uv sync" in line]

        assert syncs, "the image installs nothing with uv"
        for line in syncs:
            assert "--frozen" in line, f"an unfrozen sync: {line.strip()}"

    def test_development_dependencies_are_left_out(self) -> None:
        for line in CONTROL_PLANE.read_text().splitlines():
            if "uv sync" in line:
                assert "--no-dev" in line, f"a sync that installs dev tooling: {line.strip()}"


class TestTheHealthcheckAsksSomethingReal:
    def test_it_calls_the_readiness_endpoint(self) -> None:
        """Readiness, not liveness.

        Liveness answers from the process and would say yes while the database was gone.
        Readiness is the endpoint that checks dependencies, which is the question an
        orchestrator is actually asking.
        """
        text = CONTROL_PLANE.read_text()
        assert "HEALTHCHECK" in text
        assert "/health/ready" in text
        assert "/health/live" not in text

    def test_it_gives_the_process_time_to_start(self) -> None:
        """Without a start period, a slow first boot is reported as a failing container and
        restarted -- repeatedly, and always just before it would have come up."""
        assert re.search(r"--start-period=\d+s", CONTROL_PLANE.read_text())


class TestTheApiServesOneProcess:
    def test_uvicorn_is_not_left_to_choose_its_own_concurrency(self) -> None:
        """One worker, per the capacity plan. uvicorn's own default forks per core, which on
        the deployment host would spend the API's 90 MB budget several times over."""
        command = [
            line for line in CONTROL_PLANE.read_text().splitlines() if line.startswith("CMD")
        ]
        assert len(command) == 1
        assert '"--workers", "1"' in command[0]

    def test_the_application_is_built_from_settings_rather_than_imported(self) -> None:
        """`--factory`, because a module-level application would read configuration at import
        time -- which is also what makes a second one impossible to build in a test."""
        assert "--factory" in CONTROL_PLANE.read_text()


# ------------------------------------------------------------ the deployment ---

COMPOSE = PROJECT_ROOT / "docker-compose.yml"


def compose() -> dict[str, Any]:
    """The deployment file, parsed.

    Parsed rather than pattern-matched, because what these tests assert is structural: which
    service holds which mount, and which holds a port. A regular expression over YAML would
    pass on a file that put the Docker socket in the API.
    """
    parsed: dict[str, Any] = yaml.safe_load(COMPOSE.read_text())
    return parsed


def services() -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = compose()["services"]
    return found


class TestOnlyTheEdgeIsReachable:
    """The database and Redis have no host port at all.

    Not "they require a password" -- they are not addressable. A published PostgreSQL on a
    public host is found by a scanner within the hour, and the only defence that does not
    depend on getting authentication exactly right is having no route to it.
    """

    def test_nginx_is_the_only_service_with_published_ports(self) -> None:
        published = {name: spec["ports"] for name, spec in services().items() if spec.get("ports")}

        assert set(published) == {"nginx"}

    def test_the_api_is_exposed_to_the_network_but_not_the_host(self) -> None:
        api = services()["api"]

        assert "ports" not in api
        assert api["expose"] == ["8000"]

    def test_every_service_is_on_the_private_network(self) -> None:
        for name, spec in services().items():
            assert spec.get("networks") == ["private"], f"{name} is not on the private network"


class TestTheDockerSocketGoesToOneService:
    """The worker starts containers; nothing else has any reason to reach the daemon.

    A read-only socket is still root on the host by another name -- anything that can create
    a container can mount `/`. Which service holds it is the single most consequential line
    in this file, so it is asserted by exclusion rather than by inspection: a new service
    with a socket fails this test without anybody remembering to add one.
    """

    def test_only_the_worker_holds_it(self) -> None:
        holders = {
            name
            for name, spec in services().items()
            if any("docker.sock" in str(volume) for volume in spec.get("volumes", []))
        }

        assert holders == {"worker"}

    def test_it_is_mounted_read_only(self) -> None:
        volumes = services()["worker"]["volumes"]
        socket = next(volume for volume in volumes if "docker.sock" in str(volume))

        assert str(socket).endswith(":ro")


class TestTheMemoryBudgetIsWrittenDown:
    """§4's figures, as limits rather than intentions.

    A process over its share is killed and restarted, which is visible in `docker ps` and in
    the logs. Without limits it takes the host's memory instead, and every other service gets
    slower for a reason nobody can attribute to it.
    """

    def test_every_service_declares_a_limit(self) -> None:
        for name, spec in services().items():
            assert spec.get("mem_limit"), f"{name} has no memory limit"

    def test_the_total_leaves_room_for_a_sandbox(self) -> None:
        """The control plane plus one 256 MB sandbox has to fit in 1 GB.

        The sandbox is not in this file -- the worker starts it -- so its share has to be
        subtracted here or the limits would add up to a host that cannot run a job.
        """
        limits = [spec["mem_limit"] for spec in services().values()]
        total = sum(int(str(limit).rstrip("m")) for limit in limits)
        # `migrate` exits before the long-running services matter, so its share is not
        # resident at the same time as the rest.
        resident = total - int(str(services()["migrate"]["mem_limit"]).rstrip("m"))

        assert resident + 256 <= 1024, f"the control plane and a sandbox need {resident + 256} MB"


class TestMigrationsRunOnceBeforeAnythingElse:
    def test_both_long_running_services_wait_for_them(self) -> None:
        """Not from the API's startup: two processes racing to migrate one database is a
        deadlock on a good day and a half-applied schema on a bad one."""
        for name in ("api", "worker"):
            condition = services()[name]["depends_on"]["migrate"]["condition"]
            assert condition == "service_completed_successfully"

    def test_the_migration_service_does_not_restart(self) -> None:
        """`unless-stopped` on a one-shot container is an infinite loop of migrations."""
        assert services()["migrate"]["restart"] == "no"


class TestTheControlPlaneCannotWriteToItself:
    @pytest.mark.parametrize("name", ["api", "worker", "migrate"])
    def test_the_root_filesystem_is_read_only(self, name: str) -> None:
        assert services()[name]["read_only"] is True

    @pytest.mark.parametrize("name", ["api", "worker", "migrate", "nginx"])
    def test_no_service_may_gain_privileges(self, name: str) -> None:
        assert "no-new-privileges:true" in services()[name]["security_opt"]

    def test_the_one_writable_path_is_the_workspace_volume(self) -> None:
        """A read-only root with no writable workspace would fail on the first checkout, and
        a writable root would let a compromised worker persist."""
        volumes = services()["worker"]["volumes"]
        workspaces = [v for v in volumes if "workspaces" in str(v)]

        assert len(workspaces) == 1
        assert not str(workspaces[0]).endswith(":ro")


class TestEveryImageIsPinned:
    def test_no_service_names_a_floating_tag(self) -> None:
        for name, spec in services().items():
            image = spec.get("image")
            if image is None or image.startswith("${"):
                # Built from this repository: pinned by the deploy pipeline, which substitutes
                # a digest, with a local tag as the fallback for a developer's machine.
                continue
            assert DIGEST.search(image), f"{name} uses a floating image: {image}"


class TestLogsCannotFillTheDisk:
    def test_every_service_caps_its_own_log(self) -> None:
        """Disk is a budget too. An unbounded json-file log is the most common way a small
        host runs out of space, and it fails everything at once when it does."""
        for name, spec in services().items():
            options = spec.get("logging", {}).get("options", {})
            assert options.get("max-size"), f"{name} has no log size cap"
            assert options.get("max-file"), f"{name} keeps unbounded log files"


# ----------------------------------------------------------- the host tuning ---

POSTGRES_CONF = PROJECT_ROOT / "deploy" / "postgres" / "postgresql.conf"
REDIS_CONF = PROJECT_ROOT / "deploy" / "redis" / "redis.conf"
HOST_SCRIPT = PROJECT_ROOT / "deploy" / "host" / "prepare-host.sh"


def postgres_settings() -> dict[str, str]:
    """The file's settings, as a mapping, comments and blank lines dropped."""
    values: dict[str, str] = {}
    for line in POSTGRES_CONF.read_text().splitlines():
        stripped = line.split("#", 1)[0].strip()
        if "=" in stripped:
            name, _, value = stripped.partition("=")
            values[name.strip()] = value.strip().strip("'")
    return values


def redis_directives() -> dict[str, str]:
    values: dict[str, str] = {}
    for line in REDIS_CONF.read_text().splitlines():
        stripped = line.split("#", 1)[0].strip()
        if stripped and " " in stripped:
            name, _, value = stripped.partition(" ")
            values[name.strip()] = value.strip()
    return values


class TestPostgresIsSizedForTheHost:
    """§4's figures, in the file the server reads.

    Each is a share of a 140 MB budget on a 1 GB host. Raising any of them means taking the
    memory from another row of that table, which is why they are asserted literally rather
    than as "something reasonable".
    """

    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("shared_buffers", "96MB"),
            ("work_mem", "4MB"),
            ("maintenance_work_mem", "32MB"),
            ("effective_cache_size", "256MB"),
            ("max_connections", "20"),
        ],
    )
    def test_the_capacity_plan_figure_is_what_is_configured(self, name: str, expected: str) -> None:
        assert postgres_settings()[name] == expected

    def test_the_connection_ceiling_matches_what_the_pool_is_sized_against(self) -> None:
        """The pool takes no overflow and is sized against this number.

        If the server allowed more, a connection leak would have room to grow and would
        reach the host instead of failing a test. If it allowed fewer, a migration running
        beside the API and the worker would be refused.
        """
        from app.core.config import Settings

        settings = Settings(_env_file=None)
        ceiling = int(postgres_settings()["max_connections"])
        # Both services, each with a full pool. No overflow is configured, which is what
        # makes this number an upper bound rather than an estimate.
        in_use = settings.database_pool_size * 2

        assert in_use < ceiling, "the two services together can exhaust the server"

    @pytest.mark.parametrize("name", ["fsync", "synchronous_commit", "full_page_writes"])
    def test_durability_is_not_traded_away(self, name: str) -> None:
        """The test cluster turns these off because its data is disposable. This one must
        not: a crash that loses the last commits leaves jobs marked running that nothing will
        ever finish, and no amount of retrying finds them."""
        assert postgres_settings()[name] == "on"

    def test_a_transaction_cannot_be_left_open_forever(self) -> None:
        """One idle transaction holds a connection out of a pool of twenty and blocks VACUUM
        behind its snapshot -- on a host whose disk is a budget too."""
        assert "idle_in_transaction_session_timeout" in postgres_settings()
        assert "statement_timeout" in postgres_settings()


class TestRedisHoldsAQueueAndNothingElse:
    def test_the_memory_ceiling_is_the_budgeted_one(self) -> None:
        assert redis_directives()["maxmemory"] == "48mb"

    def test_nothing_is_ever_evicted(self) -> None:
        """An evicted key here is a pull request that was accepted with a 202 and then never
        reviewed -- the one failure this system is built to avoid. Refusing the write instead
        is visible: the enqueue fails, the outbox row stays unclaimed, the next pass retries.
        """
        assert redis_directives()["maxmemory-policy"] == "noeviction"

    def test_persistence_is_off_on_both_paths(self) -> None:
        """A snapshot forks the process, and a fork under a write burst doubles its resident
        memory on a host with no room for that. PostgreSQL is the durable record."""
        text = REDIS_CONF.read_text()
        assert 'save ""' in text
        assert "appendonly no" in text

    def test_the_destructive_commands_are_gone(self) -> None:
        text = REDIS_CONF.read_text()
        assert 'rename-command FLUSHALL ""' in text
        assert 'rename-command FLUSHDB ""' in text


class TestThePreparationScriptIsSafeToRunTwice:
    """Idempotence is the property that matters: this is re-run after a rebuild.

    A script that appended a second swapfile entry to `/etc/fstab`, or a second cron line,
    would be correct the first time and wrong every time after.
    """

    def test_it_refuses_to_run_unchecked(self) -> None:
        text = HOST_SCRIPT.read_text()
        assert "set -euo pipefail" in text

    def test_every_step_checks_before_it_acts(self) -> None:
        text = HOST_SCRIPT.read_text()
        for guard in ("swapon --show", 'grep -q "^${SWAPFILE}" /etc/fstab', "if [[ -f ${cron} ]]"):
            assert guard in text, f"a step with no idempotence check: {guard}"

    def test_the_swappiness_is_low_but_not_zero(self) -> None:
        """Low enough to keep the working set resident, above zero so the swapfile is there
        when the alternative is the OOM killer taking PostgreSQL."""
        assert "vm.swappiness = 10" in HOST_SCRIPT.read_text()

    def test_volumes_are_never_pruned(self) -> None:
        """The named volumes in this deployment hold the database. `docker volume prune` on a
        host where the stack is briefly down would delete it."""
        text = HOST_SCRIPT.read_text()
        assert "volume prune" not in text
        assert "image prune" in text

    def test_the_retention_pass_is_scheduled(self) -> None:
        assert "app.db.retention" in HOST_SCRIPT.read_text()


class TestTheRetentionPassCanBeRun:
    def test_it_has_an_entry_point_the_schedule_names(self) -> None:
        """The cron line runs `python -m app.db.retention`. Without a `__main__` block that
        is a schedule which fails silently every night."""
        import app.db.retention as retention

        assert callable(retention.main)
        assert '__name__ == "__main__"' in (PROJECT_ROOT / "app/db/retention.py").read_text()

    def test_a_pass_that_could_not_finish_is_reported_as_a_failure(self) -> None:
        """Hitting the batch limit means data past its window is still on disk. Exiting zero
        there is how a 30-day policy quietly becomes a 90-day one."""
        source = (PROJECT_ROOT / "app/db/retention.py").read_text()
        assert "reached_batch_limit" in source.split("def main")[1]
        assert "SystemExit" in source.split("def main")[1]


# ------------------------------------------------------------------ the edge ---

NGINX_CONF = PROJECT_ROOT / "deploy" / "nginx" / "prguard.conf"

LOCATION = re.compile(r"^\s*location\s+(=\s+)?(\^~\s+)?(\S+)\s*\{", re.MULTILINE)


def nginx() -> str:
    return NGINX_CONF.read_text()


class TestOnlyThreePathsReachTheApplication:
    """The surface, stated as a set.

    Everything that reaches the application is a request somebody intended. A scanner's
    `/admin`, `/.env` or `/wp-login.php` gets a 404 from nginx and never becomes a Python
    frame -- which on a host with 90 MB for the API is a capacity decision as much as a
    security one.
    """

    def test_the_proxied_locations_are_exactly_the_api_and_the_two_health_paths(self) -> None:
        proxied = {
            match.group(3)
            for match in LOCATION.finditer(nginx())
            if "proxy_pass" in _block_after(nginx(), match.end())
        }

        assert proxied == {"/webhooks/github", "/health/live", "/health/ready"}

    def test_each_one_is_an_exact_match_rather_than_a_prefix(self) -> None:
        """`location /webhooks/` would also accept `/webhooks/github/../../anything`.

        A prefix match is how a config that looks like an allowlist stops being one.
        """
        for match in LOCATION.finditer(nginx()):
            path = match.group(3)
            if path in {"/webhooks/github", "/health/live", "/health/ready"}:
                assert match.group(1), f"{path} is matched by prefix, not exactly"

    def test_everything_else_is_refused_without_reaching_python(self) -> None:
        catch_all = [match for match in LOCATION.finditer(nginx()) if match.group(3) == "/"]
        assert catch_all, "there is no catch-all location"
        for match in catch_all:
            block = _block_after(nginx(), match.end())
            assert "proxy_pass" not in block
            assert "return 404" in block or "return 301" in block

    def test_the_webhook_accepts_nothing_but_a_post(self) -> None:
        block = _location_block("/webhooks/github")
        assert "limit_except POST" in block


class TestTheBodyLimitMatchesTheApplication:
    def test_nginx_refuses_what_the_application_would_refuse(self) -> None:
        """Both 2 MiB. A larger limit here would have nginx buffer a payload the application
        then rejects; a smaller one would reject deliveries the application would accept, and
        GitHub would show a delivery failure for a request that never arrived."""
        from app.core.config import Settings

        configured = Settings(_env_file=None).max_webhook_body_bytes
        assert configured == 2 * 1024 * 1024
        assert "client_max_body_size 2m;" in nginx()

    def test_a_slow_client_cannot_hold_a_connection_open(self) -> None:
        for directive in ("client_body_timeout", "client_header_timeout"):
            assert directive in nginx(), f"{directive} is not set"


class TestRateLimiting:
    def test_the_limit_is_keyed_on_something_the_caller_cannot_set(self) -> None:
        """`binary_remote_addr`, not a forwarded header.

        A header is whatever the sender wrote. A limit keyed on it is not a limit, and worse,
        it looks like one.
        """
        zones = re.findall(r"limit_req_zone\s+(\S+)", nginx())
        assert zones, "no rate limit is defined"
        for key in zones:
            assert key == "$binary_remote_addr", f"a limit keyed on {key}"

    def test_every_proxied_location_is_limited(self) -> None:
        for path in ("/webhooks/github", "/health/live", "/health/ready"):
            assert "limit_req zone=" in _location_block(path), f"{path} has no rate limit"

    def test_concurrent_connections_are_capped(self) -> None:
        assert "limit_conn conn" in nginx()


class TestTls:
    def test_only_the_current_protocols_are_offered(self) -> None:
        """1.0 and 1.1 are withdrawn and GitHub has not needed them for years. Leaving them
        on weakens every connection to serve no client."""
        protocols = re.search(r"ssl_protocols\s+([^;]+);", nginx())
        assert protocols is not None
        assert set(protocols.group(1).split()) == {"TLSv1.2", "TLSv1.3"}

    def test_plain_http_only_redirects_or_answers_the_renewal_challenge(self) -> None:
        http_block = nginx().split("listen 443", 1)[0]
        assert "return 301 https://" in http_block
        assert "acme-challenge" in http_block

    def test_the_transport_is_pinned_for_returning_callers(self) -> None:
        assert "Strict-Transport-Security" in nginx()

    def test_nothing_announces_the_stack(self) -> None:
        assert "server_tokens off;" in nginx()


def _block_after(text: str, start: int) -> str:
    """The body of the block whose opening brace is just before `start`."""
    depth = 1
    index = start
    while index < len(text) and depth:
        if text[index] == "{":
            depth += 1
        elif text[index] == "}":
            depth -= 1
        index += 1
    return text[start:index]


def _location_block(path: str) -> str:
    for match in LOCATION.finditer(nginx()):
        if match.group(3) == path:
            return _block_after(nginx(), match.end())
    raise AssertionError(f"no location for {path}")


# --------------------------------------------------------------- the pipeline ---

DEPLOY_WORKFLOW = PROJECT_ROOT / ".github" / "workflows" / "deploy.yml"


def workflow() -> dict[str, Any]:
    parsed: dict[str, Any] = yaml.safe_load(DEPLOY_WORKFLOW.read_text())
    return parsed


def workflow_text() -> str:
    return DEPLOY_WORKFLOW.read_text()


class TestADeploymentIsADecision:
    def test_nothing_deploys_on_a_push(self) -> None:
        """A deployment that fires on every push is one somebody triggers by accident."""
        # PyYAML reads the bare key `on` as the boolean True, which is YAML 1.1 behaviour;
        # GitHub's parser reads it as the string "on". Both are checked so this passes
        # whichever the key turns out to be, rather than depending on a quirk.
        parsed = workflow()
        triggers = parsed.get("on", parsed.get(True))  # type: ignore[call-overload]

        assert triggers is not None, "the workflow declares no triggers at all"
        assert set(triggers) == {"workflow_dispatch"}

    def test_it_refuses_to_run_from_anywhere_but_main(self) -> None:
        assert "github.ref != 'refs/heads/main'" in workflow_text()

    def test_a_deployment_in_progress_is_never_cancelled(self) -> None:
        """Half a deployment is worse than a late one: the migration may have run."""
        assert workflow()["concurrency"]["cancel-in-progress"] is False


class TestTheCommitIsVerifiedAgain:
    def test_the_gate_runs_against_the_commit_being_deployed(self) -> None:
        """CI having passed on this SHA earlier is a different claim: a dependency can have
        been yanked since. One runner-minute, rather than finding out on the host."""
        steps = _steps("verify")
        commands = " ".join(step.get("run", "") for step in steps)

        for gate in ("ruff check", "mypy", "pytest -m unit"):
            assert gate in commands, f"the deployment does not run {gate}"

    def test_building_waits_for_it(self) -> None:
        assert workflow()["jobs"]["build"]["needs"] == "verify"

    def test_deploying_waits_for_the_build(self) -> None:
        assert workflow()["jobs"]["deploy"]["needs"] == "build"


class TestImagesAreBuiltOffTheHost:
    def test_the_host_is_never_asked_to_build(self) -> None:
        """A build on a 1 GB box competes with the services for the memory they were
        budgeted, and buildkit's cache is the largest thing that would ever touch that disk.
        """
        remote = " ".join(step.get("run", "") for step in _steps("deploy"))

        assert "docker build" not in remote
        assert "compose build" not in remote
        assert "docker compose" in remote
        assert "pull" in remote

    def test_both_images_are_built(self) -> None:
        built = {
            step["with"]["file"]
            for step in _steps("build")
            if step.get("uses", "").startswith("docker/build-push-action")
        }

        assert built == {"Dockerfile", "app/sandbox/Dockerfile.sandbox"}

    def test_what_is_deployed_is_named_by_digest(self) -> None:
        """A tag can be overwritten; a digest cannot. What runs is exactly what was built and
        tested in the previous job."""
        assert "outputs.control-digest" in workflow_text()
        assert "outputs.sandbox-digest" in workflow_text()
        assert "PRGUARD_IMAGE=${CONTROL}" in workflow_text()


class TestTheHostsSecretsAreNeverWrittenFromCi:
    def test_the_deployment_writes_only_the_image_file(self) -> None:
        """`.env` lives on the host and holds every credential. A pipeline that wrote it
        could lose them in a failed run, and would have to hold them to write it."""
        remote = " ".join(step.get("run", "") for step in _steps("deploy"))

        assert ".env.images" in remote
        assert "> /opt/prguard/.env\n" not in remote
        assert "cat > .env\n" not in remote

    def test_no_source_is_copied_to_the_host(self) -> None:
        """The source is in the images. A host with a copy of the tree is a host where the
        running code and the files on disk can disagree."""
        rsync = next(step for step in _steps("deploy") if "rsync" in step.get("run", ""))

        assert " app " not in rsync["run"]
        assert "docker-compose.yml deploy" in rsync["run"]

    def test_the_host_key_is_pinned(self) -> None:
        """`StrictHostKeyChecking=no` would accept whatever answers on that address, which is
        the whole of what SSH protects against."""
        text = workflow_text()

        assert "DEPLOY_KNOWN_HOSTS" in text
        assert "StrictHostKeyChecking=no" not in text


class TestMigrationsRunBeforeTheNewCode:
    def test_they_are_their_own_step(self) -> None:
        """`up` alone would start the API and the worker against whichever schema was there."""
        remote = next(
            step for step in _steps("deploy") if "run --rm migrate" in step.get("run", "")
        )
        run = remote["run"]

        assert run.index("run --rm migrate") < run.index("up -d")

    def test_the_images_are_pulled_before_anything_stops(self) -> None:
        """A failed pull then costs nothing. A failed pull after the containers are down is
        an outage."""
        remote = next(step for step in _steps("deploy") if "pull --quiet" in step.get("run", ""))
        run = remote["run"]

        assert run.index("pull --quiet") < run.index("run --rm migrate")


class TestADeploymentIsNotFinishedUntilItIsReady:
    def test_readiness_is_checked_rather_than_assumed(self) -> None:
        """A container can be running and unable to reach anything it needs."""
        remote = " ".join(step.get("run", "") for step in _steps("deploy"))

        assert "/health/ready" in remote
        assert "exit 1" in remote

    def test_a_failure_reports_what_the_services_said(self) -> None:
        remote = " ".join(step.get("run", "") for step in _steps("deploy"))

        assert "logs --tail" in remote


class TestRollbackIsDocumented:
    def test_the_procedure_exists(self) -> None:
        guide = (PROJECT_ROOT / "deploy" / "README.md").read_text()

        assert "## Rollback" in guide
        assert ".env.images" in guide

    def test_it_says_what_does_not_roll_back(self) -> None:
        """The schema. A rollback that quietly assumed otherwise would be a rollback that
        starts old code against a new database."""
        guide = (PROJECT_ROOT / "deploy" / "README.md").read_text()

        assert "backward compatible" in guide
        assert "downgrade" in guide


def _steps(job: str) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = workflow()["jobs"][job]["steps"]
    return steps


# ------------------------------------------------------------- the smoke test ---

SMOKE = PROJECT_ROOT / "deploy" / "smoke.sh"


class TestTheSmokeScriptAsksTheRightQuestion:
    def test_it_waits_for_a_terminal_state_rather_than_the_202(self) -> None:
        """Accepting a delivery is the easy half.

        A `curl` that gets a 202 proves the edge and the database write. It says nothing
        about whether a worker ever ran the job, which is the only question an operator
        actually has after a deploy.
        """
        text = SMOKE.read_text()

        assert "wait_for_a_terminal_state" in text
        assert "FROM pr_jobs" in text

    def test_it_knows_every_terminal_state(self) -> None:
        """The list in the script and the enum in the code, asserted equal.

        A new terminal state would otherwise make the script wait out its timeout and call a
        working deployment broken -- the kind of failure that gets a smoke test deleted.
        """
        from app.core.enums import TERMINAL_JOB_STATES

        case = re.search(r"\n\s+([a-z_|]+)\)\n\s+pass \"terminal", SMOKE.read_text())
        assert case is not None, "the script matches no terminal states"
        listed = set(case.group(1).split("|"))

        assert listed == {state.value for state in TERMINAL_JOB_STATES}

    def test_it_demands_exactly_202(self) -> None:
        """A 200 would mean a redirect answered instead of the endpoint, and a 2xx range
        check would accept it."""
        assert '== "202"' in SMOKE.read_text()

    def test_the_secret_never_reaches_a_command_line(self) -> None:
        """A secret in an argument is in the process table and in the shell's history."""
        text = SMOKE.read_text()

        assert '-hmac "${secret}"' in text
        assert "grep -E '^PRGUARD_GITHUB_WEBHOOK_SECRET='" in text

    def test_it_signs_the_bytes_it_sends(self) -> None:
        """Signing a re-serialized copy is the classic way to make a signature check pass
        locally and fail in production."""
        text = SMOKE.read_text()

        assert "--data-binary" in text
        assert "printf '%s' \"${payload}\"" in text

    def test_it_touches_no_real_repository(self) -> None:
        assert "does-not-exist" in SMOKE.read_text()

    def test_it_checks_the_host_afterwards(self) -> None:
        text = SMOKE.read_text()

        assert "prguard.owner=prguard" in text
        assert "free -m" in text


class TestTheExampleEnvironmentFileIsUsable:
    """`.env.example` is copied, not read. A mistake in it is inherited silently."""

    def test_no_key_is_defined_twice(self) -> None:
        """A repeated key is worse than a missing one.

        Both lines look authoritative in an editor, the parser keeps the last,
        and whoever fills in the first one gets the second one's value with no
        error anywhere. This file had `PRGUARD_SANDBOX_IMAGE` twice -- a tag on
        one line and an empty value five lines below it.
        """
        lines = (PROJECT_ROOT / ".env.example").read_text().splitlines()
        keys = [
            line.split("=", 1)[0]
            for line in lines
            if "=" in line and not line.lstrip().startswith("#")
        ]

        duplicated = sorted({key for key in keys if keys.count(key) > 1})
        assert not duplicated, f"defined more than once in .env.example: {duplicated}"

    def test_every_key_is_read_by_something(self) -> None:
        """A key nothing reads is a key somebody will set and then trust."""
        known = {f"PRGUARD_{name.upper()}" for name in Settings.model_fields}
        # Read straight from the compose file rather than through Settings.
        compose_owned = {"POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB", "PRGUARD_IMAGE"}

        for line in (PROJECT_ROOT / ".env.example").read_text().splitlines():
            if "=" not in line or line.lstrip().startswith("#"):
                continue
            key = line.split("=", 1)[0]
            assert key in known or key in compose_owned, (
                f"{key} in .env.example is not a setting and is not read by compose"
            )


class TestTheAppPrivateKeyCanReachTheProcessesThatNeedIt:
    """Outside local, App authentication is the only mode the settings accept.

    The client reads the key off disk -- there is no environment-variable form --
    so a compose file that mounts no key cannot start in staging or production
    at all. Nothing caught that, because every test either ran in local mode or
    built its settings in memory.
    """

    @staticmethod
    def _compose() -> dict[str, Any]:
        document = yaml.safe_load((PROJECT_ROOT / "docker-compose.yml").read_text())
        assert isinstance(document, dict)
        services = document["services"]
        assert isinstance(services, dict)
        return services

    @staticmethod
    def _key_directory() -> str:
        """The directory the example documents the key path in.

        Read from the comment rather than from a value, because the three App
        settings have to be set together or not at all -- filling this one in
        would make a freshly copied example fail to validate.
        """
        text = (PROJECT_ROOT / ".env.example").read_text()
        match = re.search(r"(/run/secrets/[A-Za-z0-9._-]+\.pem)", text)
        assert match, ".env.example documents no path for the GitHub App key"
        return str(PurePosixPath(match.group(1)).parent)

    @pytest.mark.parametrize("service", ["api", "worker"])
    def test_the_key_directory_is_mounted(self, service: str) -> None:
        mounts = self._compose()[service].get("volumes") or []
        target = self._key_directory()

        mounted = [entry for entry in mounts if entry.split(":")[1] == target]
        assert mounted, f"{service} reads the GitHub App key from {target} and mounts nothing there"
        assert mounted[0].endswith(":ro"), f"{service} mounts {target} writable"

    def test_the_key_is_not_handed_to_services_that_do_not_call_github(self) -> None:
        """`migrate` runs alembic. A credential it cannot use is a credential it cannot leak."""
        mounts = self._compose()["migrate"].get("volumes") or []
        target = self._key_directory()

        assert not [entry for entry in mounts if entry.split(":")[1] == target], (
            f"migrate mounts {target} and has no reason to"
        )

    def test_the_key_directory_survives_a_deployment(self) -> None:
        """`rsync --delete` cleans inside the paths it is given.

        The key lives beside `.env` at the top of the deployment directory for
        the same reason `.env` does: the deploy sends `deploy/`, so anything
        inside `deploy/` is deleted when it is not in the repository -- and the
        key never is.
        """
        host_path = None
        for entry in self._compose()["api"]["volumes"]:
            if entry.split(":")[1] == self._key_directory():
                host_path = entry.split(":")[0]
        assert host_path is not None

        assert not host_path.startswith("./deploy/"), (
            f"{host_path} is inside the directory deploy.yml rsyncs with --delete"
        )


class TestTheDigestsTheDeployPinsReachTheProcesses:
    """`--env-file` and `env_file:` are not the same thing, and the difference is silent.

    The deploy writes both digests to `.env.images` and passes it with
    `--env-file`, which feeds compose's own `${...}` substitution. That is
    enough for `image:`, so the control plane runs the right build. It is not
    enough for `PRGUARD_SANDBOX_IMAGE`, which no `${...}` reads -- the worker
    takes it from its own environment to know which image to start a sandbox
    from. It never arrived, so every deployment pinned a sandbox digest the
    worker could not see.
    """

    @staticmethod
    def _service(name: str) -> dict[str, Any]:
        document = yaml.safe_load((PROJECT_ROOT / "docker-compose.yml").read_text())
        service = document["services"][name]
        assert isinstance(service, dict)
        return service

    @pytest.mark.parametrize("service", ["api", "worker"])
    def test_the_sandbox_digest_is_put_into_the_environment(self, service: str) -> None:
        environment = self._service(service).get("environment") or {}

        assert "PRGUARD_SANDBOX_IMAGE" in environment, (
            f"{service} never receives PRGUARD_SANDBOX_IMAGE, so the digest the deploy "
            "pins does not reach the process that starts sandboxes"
        )
        assert "PRGUARD_SANDBOX_IMAGE" in str(environment["PRGUARD_SANDBOX_IMAGE"]), (
            "the value must interpolate the variable the deploy writes"
        )

    def test_the_images_file_is_not_read_wholesale(self) -> None:
        """`.env.images` also carries PRGUARD_IMAGE, which is not a setting.

        Listing the whole file under `env_file:` would put it in the container's
        environment, where the unknown-variable guard refuses it and the process
        will not start. The digest is named one variable at a time instead.
        """
        declared = self._service("worker").get("env_file") or []
        paths = [item["path"] if isinstance(item, dict) else item for item in declared]

        assert ".env.images" not in paths

    def test_the_deploy_writes_what_the_services_read(self) -> None:
        """The two halves live in different files; nothing but this ties them together."""
        workflow = (PROJECT_ROOT / ".github" / "workflows" / "deploy.yml").read_text()

        assert "/opt/prguard/.env.images" in workflow
        for setting in ("PRGUARD_IMAGE=", "PRGUARD_SANDBOX_IMAGE="):
            assert setting in workflow, f"the deploy no longer writes {setting}"
