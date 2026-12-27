"""The project site's claims, checked against this repository.

`frontend/` is a static page with no connection to the running system, which is
deliberate -- but it makes assertions about this code, and a page that says
"`tests/unit/test_pipeline.py` fails if this is removed" is worse than silent
when that file has been renamed. It reads as authoritative and it is wrong.

So the claims that name something in this repository are checked here. What this
cannot check is whether the prose is true; what it can check is that every file,
state, metric and configuration value the site points at still exists.
"""

import json
import re
import subprocess

import pytest

from tests.conftest import PROJECT_ROOT

pytestmark = pytest.mark.unit

FRONTEND = PROJECT_ROOT / "frontend"
DATA = FRONTEND / "src" / "data"


def sources() -> str:
    """Every TypeScript source of the site, concatenated.

    Concatenated rather than parsed: this file is checking for the presence of
    strings that name things in the repository, and a TypeScript parser in a
    Python test suite would be a dependency bought for nothing.
    """
    return "\n".join(
        path.read_text() for path in sorted(FRONTEND.glob("src/**/*.ts*")) if path.is_file()
    )


class TestTheSiteExistsAtAll:
    def test_it_has_an_entry_point_and_data(self) -> None:
        """A guard on every other test here: if the site moves, these all pass
        vacuously against an empty string."""
        assert (FRONTEND / "index.html").exists()
        assert (FRONTEND / "src" / "App.tsx").exists()
        assert len(sources()) > 10_000


class TestEveryFileItPointsAtExists:
    def test_the_test_files_it_names_are_real(self) -> None:
        """The safety section says, of each guard, which test fails without it."""
        named = set(re.findall(r"tests/[a-z_/]+\.py", sources()))

        assert named, "the site names no test files"
        for path in sorted(named):
            assert (PROJECT_ROOT / path).exists(), f"the site points at a missing {path}"

    def test_the_source_files_it_names_are_real(self) -> None:
        named = set(re.findall(r"app/[a-z_/]+\.py", sources()))

        assert named, "the site names no source files"
        for path in sorted(named):
            assert (PROJECT_ROOT / path).exists(), f"the site points at a missing {path}"

    def test_the_documents_it_links_to_are_real(self) -> None:
        linked = set(re.findall(r"blob/main/([A-Za-z0-9_./-]+)", sources()))

        assert linked, "the site links to no documents"
        for path in sorted(linked):
            assert (PROJECT_ROOT / path).exists(), f"the site links to a missing {path}"


class TestEveryValueItQuotesIsTheRealOne:
    def test_the_job_states_are_the_real_ones(self) -> None:
        """The site transcribes the state machine. A state renamed in the enum
        and not on the page is a diagram that lies."""
        from app.core.enums import JobState

        declared = re.search(r"export const JOB_STATES = \[(.*?)\] as const;", sources(), re.DOTALL)
        assert declared, "JOB_STATES is no longer declared the way this test reads it"
        on_the_page = set(re.findall(r'"([a-z_]+)"', declared.group(1)))

        assert on_the_page == {state.value for state in JobState}

    def test_the_transitions_are_the_real_ones(self) -> None:
        from app.core.enums import ALLOWED_JOB_TRANSITIONS, JobState

        text = (DATA / "states.ts").read_text()
        forward = re.search(r"export const FORWARD[^=]*= \{(.*?)\n\};", text, re.DOTALL)
        assert forward

        for line in forward.group(1).strip().splitlines():
            match = re.match(r"\s*([a-z_]+): \[(.*?)\],", line)
            assert match, f"could not read the transition row: {line!r}"
            source = JobState(match.group(1))
            targets = {JobState(value) for value in re.findall(r'"([a-z_]+)"', match.group(2))}
            allowed = ALLOWED_JOB_TRANSITIONS[source]

            assert targets <= allowed, (
                f"the site shows {source.value} → "
                f"{sorted(state.value for state in targets - allowed)}, which the enum forbids"
            )

    def test_the_escape_transitions_are_the_real_ones(self) -> None:
        from app.core.enums import ALLOWED_JOB_TRANSITIONS, JobState

        text = (DATA / "states.ts").read_text()
        escapes = re.search(r"export const ESCAPES[^=]*= \[(.*?)\];", text, re.DOTALL)
        assert escapes
        shown = {JobState(value) for value in re.findall(r'"([a-z_]+)"', escapes.group(1))}

        # The page's claim is that these are reachable from *every* non-terminal
        # state, which is a stronger statement than any single row.
        for state, allowed in ALLOWED_JOB_TRANSITIONS.items():
            if not allowed:
                continue
            assert shown <= allowed, f"{state.value} cannot reach every escape the site lists"

    def test_the_memory_figures_match_the_compose_file(self) -> None:
        """The architecture diagram labels each service with its `mem_limit`."""
        import yaml

        compose = yaml.safe_load((PROJECT_ROOT / "docker-compose.yml").read_text())
        real = {
            name: int(str(service["mem_limit"]).removesuffix("m"))
            for name, service in compose["services"].items()
            if "mem_limit" in service
        }

        text = (DATA / "measurements.ts").read_text()
        shown = {
            name: int(mb) for name, mb in re.findall(r'\{ name: "([a-z]+)", mb: (\d+) \}', text)
        }

        assert shown, "the site quotes no memory figures"
        for name, mb in shown.items():
            assert real.get(name) == mb, (
                f"the site says {name} is {mb}m; compose says {real.get(name)}m"
            )

    def test_the_test_counts_are_not_overstated(self) -> None:
        """The site quotes how many tests each tier holds.

        Asserted as a bound rather than as equality, for two reasons. The first
        is that an exact match is self-referential: this test lives in the unit
        tier, so adding it changed the number it checks, and so would every test
        added afterwards. A guard that breaks on every unrelated commit is a
        guard somebody deletes.

        The second is that the two directions are not equally bad. Claiming more
        tests than exist is a false claim; running a few more than the page says
        is a page that is slightly behind. So the page may never overstate, and
        may fall no more than two per cent short.
        """
        text = (DATA / "measurements.ts").read_text()
        quoted = {
            tier: int(count)
            for tier, count in re.findall(r'tier: "([a-z]+)", needs: "[^"]*", count: (\d+)', text)
        }

        assert quoted, "the site quotes no test counts"
        for tier, count in quoted.items():
            collected = subprocess.run(  # noqa: S603
                ["uv", "run", "pytest", "-o", "addopts=", "-m", tier, "--collect-only", "-q"],  # noqa: S607
                cwd=PROJECT_ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            match = re.search(r"^(\d+)/", collected.stdout.strip().splitlines()[-1])
            if match is None:
                match = re.search(r"^(\d+)\b", collected.stdout.strip().splitlines()[-1])
            assert match, f"could not read the collected count for {tier}"

            actual = int(match.group(1))
            assert count <= actual, f"the site claims {tier} has {count} tests; only {actual} exist"
            drift = (actual - count) / actual
            assert drift <= 0.02, (
                f"the site says {tier} has {count} tests and {actual} exist "
                f"({drift:.1%} behind) -- update frontend/src/data/measurements.ts"
            )

    def test_the_social_card_agrees_with_the_page(self) -> None:
        """The card is a PNG, so nothing about it fails loudly.

        Nobody looks at an og:image again after writing it, and it is the one
        artefact that travels on its own -- into a chat window, a timeline, a
        preview card -- with none of the page's caveats beside it. So the figures
        on it are read out of the generator it is rendered from and checked
        against the same data the page uses.
        """
        card = (FRONTEND / "og" / "card.html").read_text()
        measurements = (DATA / "measurements.ts").read_text()

        total = sum(
            int(count)
            for count in re.findall(r'tier: "[a-z]+", needs: "[^"]*", count: (\d+)', measurements)
        )
        assert f"<b>{total:,}</b>" in card, (
            f"the card does not show the real total of {total:,} tests -- "
            "re-render it with frontend/og/render.sh"
        )

        host_mb = int(re.search(r"hostMb: (\d+)", measurements).group(1))  # type: ignore[union-attr]
        assert f"<b>{host_mb // 1024} GB</b>" in card, "the card quotes the wrong host size"

        # The claim the whole project rests on has to be the one on the card.
        assert "never pushes" in card

        rendered = FRONTEND / "public" / "og.png"
        assert rendered.exists(), "frontend/public/og.png is missing"
        assert rendered.stat().st_size > 10_000, "og.png looks empty"

    def test_the_card_is_declared_at_an_absolute_url(self) -> None:
        """A scraper fetches the URL in the tag; it does not resolve it."""
        html = (FRONTEND / "index.html").read_text()
        image = re.search(r'property="og:image" content="([^"]+)"', html)
        assert image, "no og:image is declared"
        assert image.group(1).startswith("https://"), (
            f"og:image must be absolute, got {image.group(1)}"
        )
        assert image.group(1).endswith("/og.png")

    def test_the_sandbox_flags_are_the_real_ones(self) -> None:
        """Each flag the safety section names must appear in the runner."""
        runner = (PROJECT_ROOT / "app" / "sandbox" / "docker_runner.py").read_text()
        text = (DATA / "safety.ts").read_text()
        flags = set(re.findall(r'\{\s*flag: "([a-z_]+)"', text))

        assert flags, "the site names no sandbox flags"
        for flag in sorted(flags):
            assert flag in runner, f"the site names a {flag} flag the runner does not set"


class TestTheSiteCannotShipASecret:
    def test_no_credential_shape_appears_in_it(self) -> None:
        """The site is the most public thing in this repository and the easiest
        place to paste a real token into a sample."""
        from app.core.redaction import SECRET_SHAPES

        text = sources() + (FRONTEND / "index.html").read_text()
        for shape in SECRET_SHAPES:
            assert not shape.search(text), f"a credential shape matched: {shape.pattern}"

    def test_it_reaches_no_service_at_runtime(self) -> None:
        """The page is static on purpose: it holds no credentials because it
        calls nothing. A `fetch` would be the first step away from that."""
        text = sources()

        for forbidden in ("fetch(", "XMLHttpRequest", "WebSocket(", "EventSource("):
            assert forbidden not in text, f"the site calls {forbidden}; it is meant to be static"

    def test_the_sample_data_is_labelled_as_a_sample(self) -> None:
        """The walkthrough shows a pull request that does not exist. A reader
        must be able to tell that without reading the source."""
        assert "sample pull request" in sources()


class TestTheLockfileIsHonoured:
    def test_the_lockfile_is_committed(self) -> None:
        """CI installs with `npm ci`, which fails without one."""
        assert (FRONTEND / "package-lock.json").exists()

    def test_it_agrees_with_the_manifest(self) -> None:
        manifest = json.loads((FRONTEND / "package.json").read_text())
        lock = json.loads((FRONTEND / "package-lock.json").read_text())

        assert lock["name"] == manifest["name"]
        declared = {**manifest.get("dependencies", {}), **manifest.get("devDependencies", {})}
        locked = lock["packages"][""]
        in_lock = {**locked.get("dependencies", {}), **locked.get("devDependencies", {})}

        assert declared == in_lock


class TestItBuildsFromAFreshCheckout:
    @pytest.mark.skipif(
        not (FRONTEND / "node_modules").exists(),
        reason="run `npm install` in frontend/ to check the type-check here",
    )
    def test_the_types_check(self) -> None:
        """Slow enough to be worth skipping locally, and CI runs it anyway --
        but a type error found here is found before a deploy rather than during
        one."""
        result = subprocess.run(
            ["npm", "run", "--silent", "typecheck"],  # noqa: S607
            cwd=FRONTEND,
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode == 0, result.stdout + result.stderr
