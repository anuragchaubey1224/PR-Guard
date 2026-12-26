"""What the sandbox image must be, asserted against the Dockerfile itself.

Reading the file rather than the built image on purpose: these are properties of what gets
built, and a test that needs Docker running would be skipped exactly when someone changes the
Dockerfile without thinking. The tests that run the image are in the `docker` tier.
"""

import pathlib
import re
from typing import Final

import pytest

pytestmark = pytest.mark.unit

DOCKERFILE: Final = pathlib.Path(__file__).resolve().parents[2] / "app/sandbox/Dockerfile.sandbox"


@pytest.fixture(scope="module")
def dockerfile() -> str:
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert text.strip(), "the Dockerfile is empty, so these tests prove nothing"
    return text


@pytest.fixture(scope="module")
def instructions(dockerfile: str) -> str:
    """The Dockerfile with its comments removed.

    Needed because a comment explaining why a floating pin would be wrong contains the very
    string that checks for one -- the first version of this file failed on its own prose.
    """
    return "\n".join(line for line in dockerfile.splitlines() if not line.lstrip().startswith("#"))


class TestTheBaseIsPinned:
    def test_it_names_a_digest(self, dockerfile: str) -> None:
        """A tag would not do.

        `python:3.12-slim` is republished, and a sandbox whose contents change under it cannot
        produce a result anyone can reason about: "the tests failed" has to mean the tests
        failed, not that the base image moved.
        """
        assert re.search(r"ARG BASE_IMAGE=\S+@sha256:[0-9a-f]{64}", dockerfile)

    def test_every_stage_builds_on_that_one_base(self, dockerfile: str) -> None:
        # Wheels are ABI-specific. A dependency installed against one CPython build and
        # imported by another fails at import time in a way that looks like the pull request's
        # fault.
        froms = re.findall(r"^FROM\s+(\S+)", dockerfile, flags=re.MULTILINE)

        assert froms, "no FROM lines were found"
        assert all(source in {"${BASE_IMAGE}", "common"} for source in froms), froms

    def test_the_two_targets_exist(self, dockerfile: str) -> None:
        targets = set(re.findall(r"^FROM\s+\S+\s+AS\s+(\S+)", dockerfile, flags=re.MULTILINE))

        assert {"deps", "sandbox"} <= targets


class TestNothingRunsAsRoot:
    def test_the_sandbox_target_drops_to_a_fixed_uid(self, dockerfile: str) -> None:
        # Fixed, so the runner can name it without asking the image. High, so it collides
        # with nothing on the host.
        assert "USER 10001:10001" in dockerfile

    def test_the_user_has_no_home_to_write_to(self, dockerfile: str) -> None:
        assert "--no-create-home" in dockerfile

    def test_the_last_user_instruction_is_not_root(self, dockerfile: str) -> None:
        users = re.findall(r"^USER\s+(\S+)", dockerfile, flags=re.MULTILINE)

        assert users
        assert all(not user.startswith(("0", "root")) for user in users), users


class TestNoBuildToolchain:
    def test_the_image_checks_for_one_at_build_time(self, dockerfile: str) -> None:
        """A pull request needing a compiler is refused earlier, by the wheels-only rule.

        The check is in the build rather than only in a test, so a base image that starts
        shipping gcc fails the build instead of quietly widening what a sandbox can do.
        """
        assert "for tool in gcc cc g++ make ld" in dockerfile

    def test_no_compiler_is_installed(self, instructions: str) -> None:
        installs = re.findall(r"apt-get install[^\n]*", instructions)

        assert installs == [], installs


class TestTheSandboxCannotInstallAnything:
    def test_pip_is_removed_from_it(self, dockerfile: str) -> None:
        # The container has no network, so this changes nothing an attacker could otherwise
        # do. It removes the tooling that would make a future misconfiguration exploitable,
        # and removes `setup.py` execution as a path entirely.
        assert "pip uninstall --yes pip setuptools wheel" in dockerfile

    def test_pytest_is_pinned_exactly(self, instructions: str) -> None:
        # The version of pytest is part of what makes a run reproducible.
        assert re.search(r'"pytest==\d+\.\d+(\.\d+)?"', instructions)
        assert "pytest>=" not in instructions


class TestTheRunnerStatesTheCommand:
    def test_the_image_declares_no_default(self, instructions: str) -> None:
        # An image-level default is a thing to forget to override.
        assert not re.search(r"^(ENTRYPOINT|CMD)\b", instructions, flags=re.MULTILINE)
