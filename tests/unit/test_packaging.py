"""What the images promise, asserted against the files that build them.

A Dockerfile is configuration that nobody reviews twice. These are the properties whose loss
would not fail any other test and would not be visible in a running system until it mattered:
a floating base image, a root process, a credential in a layer.

Read as text rather than built, so the whole file runs in the fast tier. The docker tier
builds the image and checks the result.
"""

import re
from pathlib import Path

import pytest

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
