"""Gating for the tier that needs a real Docker Engine and the built images.

Same bargain as the integration tier: a skip on a laptop, a failure in CI. A tier that
reports green while running nothing is worse than no tier at all, because it looks like
coverage.
"""

import os
import pathlib
import shutil
import subprocess
from typing import NoReturn

import pytest

REQUIRE_DOCKER = os.environ.get("PRGUARD_TEST_REQUIRE_DOCKER") == "1"

SANDBOX_IMAGE = os.environ.get("PRGUARD_SANDBOX_IMAGE", "prguard-sandbox:local")
DEPS_IMAGE = os.environ.get("PRGUARD_DEPS_IMAGE", "prguard-deps:local")


def _unavailable(message: str) -> NoReturn:
    if REQUIRE_DOCKER:
        pytest.fail(message, pytrace=False)
    pytest.skip(message, allow_module_level=True)


def _image_present(reference: str) -> bool:
    result = subprocess.run(  # noqa: S603
        ["docker", "image", "inspect", reference],  # noqa: S607
        capture_output=True,
        check=False,
    )
    return result.returncode == 0


@pytest.fixture(scope="session", autouse=True)
def _docker_is_usable() -> None:
    """Checked once, before anything tries to start a container.

    Asking first turns "connection refused to /var/run/docker.sock" at the fortieth line of a
    traceback into one sentence saying what to run.
    """
    if shutil.which("docker") is None:
        _unavailable("docker is not on PATH")
    probe = subprocess.run(
        ["docker", "info"],  # noqa: S607
        capture_output=True,
        check=False,
    )
    if probe.returncode != 0:
        _unavailable("the Docker daemon is not reachable; start Docker and retry")
    for image in (SANDBOX_IMAGE, DEPS_IMAGE):
        if not _image_present(image):
            _unavailable(f"{image} is not built; run `make sandbox-image`")


@pytest.fixture
def fixture_repository(tmp_path: pathlib.Path) -> pathlib.Path:
    """An empty export directory for a test to fill."""
    export = tmp_path / "export"
    export.mkdir()
    return export


@pytest.fixture
def empty_deps(tmp_path: pathlib.Path) -> pathlib.Path:
    """A dependency tree with nothing in it, which is what most fixtures need."""
    deps = tmp_path / "deps"
    deps.mkdir()
    return deps
