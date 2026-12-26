"""The two offline stages, and the flag the whole design rests on.

Stage A is a container with a network. That is only acceptable because of one flag:
`--only-binary=:all:` means a wheel is unpacked and never executed, so no `setup.py` runs and
nothing the repository wrote gets a turn. Remove it and this becomes a networked container
running untrusted code.

The runner is faked here. Whether Docker honours the flags is the `docker` tier's question.
"""

import os
import pathlib
from typing import Any

import pytest

from app.core.config import Settings
from app.core.enums import SandboxPhase
from app.core.exceptions import (
    DependencyMaterializationError,
    RepositoryTooLargeError,
    WheelUnavailableError,
)
from app.core.ports import DependencyMaterializer
from app.sandbox.deps import (
    DEPS_MOUNT,
    REQUIREMENTS_MOUNT,
    WHEELS_MOUNT,
    DependencyStages,
    sdist_only_packages,
)
from app.sandbox.docker_runner import RunResult, RunSpec

pytestmark = pytest.mark.unit


class FakeRunner:
    """Records every spec and answers from a script keyed by phase."""

    def __init__(self, **answers: RunResult) -> None:
        self.specs: list[RunSpec] = []
        self._answers = answers

    async def run(self, spec: RunSpec) -> RunResult:
        self.specs.append(spec)
        return self._answers.get(
            spec.phase.value,
            RunResult(exit_code=0, stdout="", stderr="", duration_seconds=0.1),
        )

    def spec_for(self, phase: SandboxPhase) -> RunSpec:
        return next(s for s in self.specs if s.phase is phase)

    @property
    def phases(self) -> list[SandboxPhase]:
        return [s.phase for s in self.specs]


def stages(
    tmp_path: pathlib.Path, runner: FakeRunner | None = None, **overrides: Any
) -> tuple[DependencyStages, FakeRunner]:
    actual = runner or FakeRunner()
    settings = Settings(
        _env_file=None,
        workspace_root=str(tmp_path / "workspaces"),
        deps_image="prguard-deps:test",
        **overrides,
    )
    return DependencyStages(settings, actual), actual  # type: ignore[arg-type]


def an_export(tmp_path: pathlib.Path, requirements: str | None = "httpx==0.28.1\n") -> str:
    root = tmp_path / "export"
    root.mkdir(exist_ok=True)
    if requirements is not None:
        (root / "requirements.txt").write_text(requirements)
    return str(root)


def is_directory(path: str) -> bool:
    """Asked from a synchronous helper, as elsewhere, to satisfy the no-blocking-calls rule."""
    return pathlib.Path(path).is_dir()


def failed(output: str) -> RunResult:
    return RunResult(exit_code=1, stdout="", stderr=output, duration_seconds=0.1)


class TestThePortIsSatisfied:
    def test_it_is_a_dependency_materializer(self, tmp_path: pathlib.Path) -> None:
        built, _runner = stages(tmp_path)
        materializer: DependencyMaterializer = built

        assert materializer is not None


class TestStageA:
    async def test_only_binary_is_always_passed(self, tmp_path: pathlib.Path) -> None:
        """The flag that makes a networked stage acceptable.

        A wheel is unpacked, never executed: no `setup.py` runs and no build backend is
        invoked. Without it, pip would build a source distribution, which means running code
        the pull request's author wrote, with a network, on the trusted side.
        """
        built, runner = stages(tmp_path)

        async with built.materialize(export_root=an_export(tmp_path), job_id="j1"):
            pass

        download = runner.spec_for(SandboxPhase.DEPENDENCY_DOWNLOAD)
        assert "--only-binary=:all:" in download.command

    async def test_it_is_the_only_stage_with_a_network(self, tmp_path: pathlib.Path) -> None:
        built, runner = stages(tmp_path)

        async with built.materialize(export_root=an_export(tmp_path), job_id="j2"):
            pass

        networked = [s.phase for s in runner.specs if s.networked]
        assert networked == [SandboxPhase.DEPENDENCY_DOWNLOAD]

    async def test_the_wheel_directory_is_the_only_thing_it_can_write(
        self, tmp_path: pathlib.Path
    ) -> None:
        built, runner = stages(tmp_path)

        async with built.materialize(export_root=an_export(tmp_path), job_id="j3"):
            pass

        download = runner.spec_for(SandboxPhase.DEPENDENCY_DOWNLOAD)
        writable = [m.target for m in download.mounts if not m.read_only]
        assert writable == [WHEELS_MOUNT]
        assert REQUIREMENTS_MOUNT in [m.target for m in download.mounts]

    async def test_hash_checking_is_demanded_when_hashes_were_declared(
        self, tmp_path: pathlib.Path
    ) -> None:
        # pip infers it from the file; saying it means a manifest that lost its hashes between
        # validation and here fails rather than quietly installing unverified wheels.
        export = an_export(tmp_path, "httpx==0.28.1 --hash=sha256:" + "a" * 64 + "\n")
        built, runner = stages(tmp_path)

        async with built.materialize(export_root=export, job_id="j4"):
            pass

        assert "--require-hashes" in runner.spec_for(SandboxPhase.DEPENDENCY_DOWNLOAD).command

    async def test_it_is_not_demanded_otherwise(self, tmp_path: pathlib.Path) -> None:
        built, runner = stages(tmp_path)

        async with built.materialize(export_root=an_export(tmp_path), job_id="j5"):
            pass

        assert "--require-hashes" not in runner.spec_for(SandboxPhase.DEPENDENCY_DOWNLOAD).command


class TestStageB:
    async def test_it_cannot_reach_an_index(self, tmp_path: pathlib.Path) -> None:
        # `--no-index` and `--find-links` together mean there is nowhere to fetch from even if
        # the container had a network, and it does not.
        built, runner = stages(tmp_path)

        async with built.materialize(export_root=an_export(tmp_path), job_id="j6"):
            pass

        install = runner.spec_for(SandboxPhase.DEPENDENCY_INSTALL)
        assert "--no-index" in install.command
        assert f"--find-links={WHEELS_MOUNT}" in install.command

    async def test_it_installs_into_a_plain_directory(self, tmp_path: pathlib.Path) -> None:
        # A target directory rather than a virtual environment, so the sandbox can mount the
        # result read-only and put it on PYTHONPATH.
        built, runner = stages(tmp_path)

        async with built.materialize(export_root=an_export(tmp_path), job_id="j7"):
            pass

        install = runner.spec_for(SandboxPhase.DEPENDENCY_INSTALL)
        assert "--target" in install.command
        assert DEPS_MOUNT in install.command

    async def test_transitive_packages_are_installed_too(self, tmp_path: pathlib.Path) -> None:
        """No `--no-deps`.

        Stage A downloads the whole resolved set and this stage resolves against it. With
        `--no-deps` only the declared names are installed, and the sandbox fails on the first
        transitive import -- which is exactly what happened: `import requests` answered
        `No module named 'urllib3'`.
        """
        built, runner = stages(tmp_path)

        async with built.materialize(export_root=an_export(tmp_path), job_id="j8b"):
            pass

        assert "--no-deps" not in runner.spec_for(SandboxPhase.DEPENDENCY_INSTALL).command

    async def test_the_wheels_become_read_only_to_it(self, tmp_path: pathlib.Path) -> None:
        built, runner = stages(tmp_path)

        async with built.materialize(export_root=an_export(tmp_path), job_id="j8"):
            pass

        install = runner.spec_for(SandboxPhase.DEPENDENCY_INSTALL)
        by_target = {m.target: m.read_only for m in install.mounts}
        assert by_target[WHEELS_MOUNT] is True
        assert by_target[DEPS_MOUNT] is False

    async def test_the_stages_run_in_order(self, tmp_path: pathlib.Path) -> None:
        built, runner = stages(tmp_path)

        async with built.materialize(export_root=an_export(tmp_path), job_id="j9"):
            pass

        assert runner.phases == [
            SandboxPhase.DEPENDENCY_DOWNLOAD,
            SandboxPhase.DEPENDENCY_INSTALL,
        ]


class TestBothStagesRunAsTheWorkersUser:
    async def test_not_the_images_fixed_uid(self, tmp_path: pathlib.Path) -> None:
        """These two write to bind-mounted host directories.

        A container writing as the image's uid leaves files the worker can neither read nor
        delete. The untrusted stage keeps the fixed uid, because it only ever reads.
        """
        built, runner = stages(tmp_path)

        async with built.materialize(export_root=an_export(tmp_path), job_id="j10"):
            pass

        expected = f"{os.getuid()}:{os.getgid()}"
        assert [s.user for s in runner.specs] == [expected, expected]


class TestReadingPipsRefusal:
    def test_a_package_with_versions_but_no_wheel_is_named(self) -> None:
        output = (
            "ERROR: Could not find a version that satisfies the requirement oldpkg==1.2 "
            "(from versions: 1.0, 1.1, 1.2)\n"
            "ERROR: No matching distribution found for oldpkg\n"
        )

        assert sdist_only_packages(output) == ["oldpkg"]

    def test_a_package_that_does_not_exist_is_not_called_sdist_only(self) -> None:
        # pip says the same sentence for both. The `(from versions: ...)` line is what
        # separates "this exists only as source" from "this does not exist".
        output = (
            "ERROR: Could not find a version that satisfies the requirement nosuchpkg "
            "(from versions: none)\n"
            "ERROR: No matching distribution found for nosuchpkg\n"
        )

        assert sdist_only_packages(output) == []

    def test_nothing_is_read_out_of_unrelated_output(self) -> None:
        assert sdist_only_packages("Collecting httpx\nSaved /wheels/httpx.whl\n") == []

    async def test_an_sdist_only_dependency_is_refused_by_name(
        self, tmp_path: pathlib.Path
    ) -> None:
        # Named, because a comment saying "a dependency could not be installed" sends its
        # reader to guess which one.
        runner = FakeRunner(
            dependency_download=failed(
                "ERROR: Could not find a version that satisfies the requirement oldpkg==1.2 "
                "(from versions: 1.2)\nERROR: No matching distribution found for oldpkg\n"
            )
        )
        built, _runner = stages(tmp_path, runner)

        with pytest.raises(WheelUnavailableError) as caught:
            async with built.materialize(export_root=an_export(tmp_path), job_id="j11"):
                pass

        assert caught.value.context["packages"] == ["oldpkg"]
        assert caught.value.retryable is False

    async def test_any_other_download_failure_is_an_infrastructure_problem(
        self, tmp_path: pathlib.Path
    ) -> None:
        # A refused index or a broken connection is worth retrying; a package with no wheel
        # is not.
        runner = FakeRunner(dependency_download=failed("ERROR: connection reset by peer\n"))
        built, _runner = stages(tmp_path, runner)

        with pytest.raises(DependencyMaterializationError) as caught:
            async with built.materialize(export_root=an_export(tmp_path), job_id="j12"):
                pass

        assert caught.value.retryable is True

    async def test_a_download_timeout_is_reported_as_one(self, tmp_path: pathlib.Path) -> None:
        runner = FakeRunner(
            dependency_download=RunResult(
                exit_code=-1, stdout="", stderr="", duration_seconds=300.0, timed_out=True
            )
        )
        built, _runner = stages(tmp_path, runner)

        with pytest.raises(DependencyMaterializationError, match="out of time"):
            async with built.materialize(export_root=an_export(tmp_path), job_id="j13"):
                pass

    async def test_a_failed_install_is_reported(self, tmp_path: pathlib.Path) -> None:
        runner = FakeRunner(dependency_install=failed("ERROR: incompatible wheel\n"))
        built, _runner = stages(tmp_path, runner)

        with pytest.raises(DependencyMaterializationError, match="install failed"):
            async with built.materialize(export_root=an_export(tmp_path), job_id="j14"):
                pass


class TestNothingDeclared:
    async def test_no_container_runs_at_all(self, tmp_path: pathlib.Path) -> None:
        # A repository whose tests need only the standard library and pytest. Starting two
        # containers to install nothing would be most of a minute per job.
        built, runner = stages(tmp_path)

        async with built.materialize(
            export_root=an_export(tmp_path, requirements=None), job_id="j15"
        ) as result:
            assert result.package_count == 0

        assert runner.specs == []

    async def test_an_empty_directory_is_still_produced(self, tmp_path: pathlib.Path) -> None:
        # An empty entry on PYTHONPATH is simpler for everything downstream than a path that
        # is sometimes absent, and it means the sandbox's command never varies.
        built, _runner = stages(tmp_path)

        async with built.materialize(
            export_root=an_export(tmp_path, requirements=None), job_id="j16"
        ) as result:
            assert is_directory(result.deps_path)


class TestTheCapAndTheCleanup:
    async def test_wheels_over_the_cache_cap_are_refused(self, tmp_path: pathlib.Path) -> None:
        """Measured after the download, which is the only moment it can be.

        pip has no byte budget option, so the cap is enforced by refusing to go on rather than
        by stopping part-way; the download timeout is what bounds the damage in the meantime.
        """

        class Filling(FakeRunner):
            async def run(self, spec: RunSpec) -> RunResult:
                if spec.phase is SandboxPhase.DEPENDENCY_DOWNLOAD:
                    source = next(m.source for m in spec.mounts if m.target == WHEELS_MOUNT)
                    (pathlib.Path(source) / "big.whl").write_bytes(b"x" * 5_000)
                return await super().run(spec)

        built, _runner = stages(tmp_path, Filling(), wheel_cache_max_bytes=1_000)

        with pytest.raises(RepositoryTooLargeError) as caught:
            async with built.materialize(export_root=an_export(tmp_path), job_id="j17"):
                pass

        assert caught.value.context["limit"] == 1_000

    async def test_both_directories_are_removed_afterwards(self, tmp_path: pathlib.Path) -> None:
        built, _runner = stages(tmp_path)
        seen: pathlib.Path | None = None

        async with built.materialize(export_root=an_export(tmp_path), job_id="j18") as result:
            seen = pathlib.Path(result.deps_path)

        assert seen is not None
        assert not seen.exists()
        assert not (seen.parent / "wheels").exists()

    async def test_they_are_removed_when_a_stage_fails(self, tmp_path: pathlib.Path) -> None:
        runner = FakeRunner(dependency_install=failed("boom"))
        built, _runner = stages(tmp_path, runner)

        with pytest.raises(DependencyMaterializationError):
            async with built.materialize(export_root=an_export(tmp_path), job_id="j19"):
                pass

        assert not (tmp_path / "workspaces" / "j19" / "deps").exists()
        assert not (tmp_path / "workspaces" / "j19" / "wheels").exists()

    async def test_the_generated_requirements_file_does_not_outlive_the_job(
        self, tmp_path: pathlib.Path
    ) -> None:
        built, _runner = stages(tmp_path)

        async with built.materialize(export_root=an_export(tmp_path), job_id="j20"):
            pass

        assert not (tmp_path / "workspaces" / "j20" / "requirements.prguard.txt").exists()
