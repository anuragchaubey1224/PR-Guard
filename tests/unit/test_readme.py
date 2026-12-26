"""The README's promises, checked against the repository.

A README is the one file that is read by somebody who cannot yet tell when it is wrong. Every
other document in this project is read by a person who can run the thing and see for
themselves; this one is read first, by someone deciding whether to bother.

So the commands it gives must exist, the paths it links must be there, and nothing in it may
be a credential. What it cannot check is whether the prose is true -- that is what the gate at
the end of the plan is for, and the run is recorded in the commit rather than here.
"""

import re

import pytest

from tests.conftest import PROJECT_ROOT

pytestmark = pytest.mark.unit

README = PROJECT_ROOT / "README.md"
MAKEFILE = PROJECT_ROOT / "Makefile"


def readme() -> str:
    return README.read_text()


class TestEveryCommandItGivesExists:
    def test_each_make_target_is_a_real_target(self) -> None:
        """`make test` in a README and no `test:` in the Makefile is the single most common
        way a first run fails, and the error it produces says nothing useful."""
        declared = set(re.findall(r"^([a-z][a-z-]*):", MAKEFILE.read_text(), re.MULTILINE))
        mentioned = set(re.findall(r"\bmake ([a-z][a-z-]*)\b", readme()))

        assert mentioned, "the README gives no make commands at all"
        assert mentioned <= declared, f"not in the Makefile: {sorted(mentioned - declared)}"

    def test_every_file_it_links_is_in_the_repository(self) -> None:
        links = re.findall(r"\]\((?!https?://)([^)#]+)(?:#[^)]*)?\)", readme())

        assert links, "the README links to nothing in the repository"
        for link in links:
            assert (PROJECT_ROOT / link).exists(), f"{link} does not exist"

    def test_the_anchors_it_links_to_exist(self) -> None:
        """A link to `deploy/README.md#measured-cost` is only useful if that heading is
        still called that."""
        for path, anchor in re.findall(r"\]\((?!https?://)([^)#]+)#([^)]+)\)", readme()):
            headings = re.findall(r"^#+ (.+)$", (PROJECT_ROOT / path).read_text(), re.MULTILINE)
            slugs = {re.sub(r"[^a-z0-9]+", "-", heading.lower()).strip("-") for heading in headings}
            assert anchor in slugs, f"{path} has no heading for #{anchor}"


class TestItDoesNotLeakAnything:
    def test_no_credential_shape_appears_in_it(self) -> None:
        """The README is the most public file here, and the one most likely to be written
        with a real value pasted in by accident."""
        from app.core.redaction import SECRET_SHAPES

        for shape in SECRET_SHAPES:
            assert not shape.search(readme()), f"a credential shape matched: {shape.pattern}"

    def test_it_names_no_host_and_no_person(self) -> None:
        """A deploy host's address or a maintainer's email in a public README is a thing
        somebody has to remember not to write, every time, forever. This remembers."""
        content = readme()

        assert not re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", content), "an IP address"
        assert not re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", content), "an email address"

    def test_the_example_comment_is_obviously_an_example(self) -> None:
        """The sample output shows a repository and a filename. Neither should be a real
        one, because a reader cannot tell the difference and might go looking."""
        content = readme()

        assert "<your-fork>" in content, "the clone line should not name a real fork"


class TestItSaysWhatIsAndIsNotDone:
    def test_it_states_that_nothing_is_deployed(self) -> None:
        """The honest part, and the part most likely to be quietly dropped in a later edit.
        The measured figures come from a developer's machine, and a reader deciding whether
        to trust them needs to know that without reading two more files."""
        # Emphasis stripped and whitespace collapsed. The sentence carries a `**not**` and
        # wraps across a line, neither of which a reader notices and both of which a literal
        # search does -- the first version of this test failed on its own README.
        content = re.sub(r"\s+", " ", readme().lower().replace("*", ""))

        assert "no deployment to a real host" in content

    def test_it_states_the_licence_position(self) -> None:
        assert "licence" in readme().lower() or "license" in readme().lower()

    def test_it_says_what_the_agent_will_never_do(self) -> None:
        """The property the whole design is arranged around. A reader should not have to
        infer it."""
        content = readme().lower()

        for verb in ("commit", "push", "merge", "approve"):
            assert verb in content, f"the README does not say it will not {verb}"
