"""Which diffs may be applied, and what happens to the tree when one may not.

A decision table. The point of writing it as one is the last two tests: every value of
`Refusal` has to appear somewhere in it, and the exported tree's hash has to be identical
after every single case, refused or applied.

Diffs are generated with `difflib` wherever the test is not about malformed input. Hand-typed
diffs have hand-typed mistakes in them, and a parser test that passes because its input was
wrong in a compensating way is worse than no test.
"""

import contextlib
import difflib
import hashlib
import pathlib
from typing import Any

import pytest

from app.core.config import Settings
from app.core.exceptions import UnsafePatchError
from app.sandbox.patch_applier import (
    Refusal,
    apply_patch,
    check_path,
    parse_patch,
)

pytestmark = pytest.mark.unit


def settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **overrides)


def refuses(reason: Refusal) -> Any:
    """Assert a refusal with this exact reason, and record that it was exercised."""

    class _Checker:
        def __enter__(self) -> "_Checker":
            self._raises = pytest.raises(UnsafePatchError)
            self._context = self._raises.__enter__()
            return self

        def __exit__(self, *exc: Any) -> bool:
            handled = self._raises.__exit__(*exc)
            if handled:
                # The exact reason, not merely some refusal. A test that accepted any
                # `UnsafePatchError` would pass when the path policy refused a diff the parser
                # was supposed to refuse, and the decision table would mean nothing.
                actual = self._context.value.context.get("reason")
                assert actual == str(reason), f"expected {reason!s}, got {actual!s}"
            return bool(handled)

    return _Checker()


def unified(path: str, old: str, new: str) -> str:
    """A unified diff shaped the way git shapes one.

    `difflib` is the generator but not quite the format. Given content with no trailing
    newline it emits a line that does not end in one and adds no marker, so joining its output
    produces `-b+B` on a single line -- a thing git never emits and this parser is right to
    refuse. The marker is added here, which is exactly what git does.
    """
    out: list[str] = []
    for line in difflib.unified_diff(
        old.splitlines(keepends=True),
        new.splitlines(keepends=True),
        fromfile=f"a/{path}",
        tofile=f"b/{path}",
        n=3,
    ):
        out.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    return "".join(out)


def tree_hash(root: pathlib.Path) -> str:
    """A digest of every path and every byte under a directory."""
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        digest.update(str(path.relative_to(root)).encode())
        if path.is_file() and not path.is_symlink():
            digest.update(path.read_bytes())
    return digest.hexdigest()


@pytest.fixture
def export(tmp_path: pathlib.Path) -> pathlib.Path:
    root = tmp_path / "export"
    root.mkdir()
    (root / "app.py").write_text("def add(a, b):\n    return a - b\n")
    (root / "README.md").write_text("# widgets\n")
    (root / "pkg").mkdir()
    (root / "pkg" / "util.py").write_text("VALUE = 1\n")
    return root


@pytest.fixture
def destination(tmp_path: pathlib.Path) -> pathlib.Path:
    return tmp_path / "patched"


class TestAValidPatch:
    def test_it_parses(self) -> None:
        diff = unified("app.py", "x = 1\n", "x = 2\n")

        parsed = parse_patch(diff, settings())

        assert parsed.paths == ("app.py",)
        assert parsed.hunk_count == 1

    def test_it_applies_to_the_copy(self, export: pathlib.Path, destination: pathlib.Path) -> None:
        diff = unified(
            "app.py", (export / "app.py").read_text(), "def add(a, b):\n    return a + b\n"
        )

        changed = apply_patch(diff, str(export), str(destination), settings())

        assert changed == ("app.py",)
        assert (destination / "app.py").read_text() == "def add(a, b):\n    return a + b\n"

    def test_untouched_files_come_along_unchanged(
        self, export: pathlib.Path, destination: pathlib.Path
    ) -> None:
        # The copy is the whole tree, not just the patched files: the verification run needs a
        # repository, not a handful of files.
        diff = unified(
            "app.py", (export / "app.py").read_text(), "def add(a, b):\n    return a + b\n"
        )

        apply_patch(diff, str(export), str(destination), settings())

        assert (destination / "README.md").read_text() == "# widgets\n"
        assert (destination / "pkg" / "util.py").read_text() == "VALUE = 1\n"

    def test_a_file_in_a_subdirectory(
        self, export: pathlib.Path, destination: pathlib.Path
    ) -> None:
        diff = unified("pkg/util.py", "VALUE = 1\n", "VALUE = 2\n")

        apply_patch(diff, str(export), str(destination), settings())

        assert (destination / "pkg" / "util.py").read_text() == "VALUE = 2\n"

    def test_a_single_line_hunk_without_counts(self) -> None:
        """`@@ -1 +1 @@` means one line, not none.

        Reading a missing count as zero is the classic diff-parser off-by-one, and it silently
        drops exactly the smallest change a repair is likely to make.
        """
        diff = "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"

        parsed = parse_patch(diff, settings())

        assert parsed.files[0].hunks[0].old_count == 1
        assert parsed.files[0].hunks[0].new_count == 1


class TestItAgreesWithDifflib:
    """A round trip against a reference implementation.

    `difflib` produces the diff from old to new; applying it must produce exactly new. This
    is the test that covers the parts no hand-written case reaches -- several hunks in one
    file, changes at the very first and very last line, and the trailing-newline rules.
    """

    @pytest.mark.parametrize(
        ("old", "new"),
        [
            ("a\nb\nc\n", "a\nB\nc\n"),
            ("a\nb\nc\n", "a\nb\nc\nd\n"),
            ("a\nb\nc\n", "b\nc\n"),
            ("a\nb\nc\n", "a\nb\n"),
            (
                "".join(f"line {n}\n" for n in range(40)),
                "".join(("CHANGED\n" if n in {2, 20, 38} else f"line {n}\n") for n in range(40)),
            ),
            ("only\n", "only one\n"),
            ("x = 1\n", "x = 1\ny = 2\nz = 3\n"),
            # Without a trailing newline on either side. difflib marks these with
            # "\\ No newline at end of file", which counts as neither an old line nor a new
            # one -- counting it as either makes every such hunk look truncated.
            ("a\nb", "a\nB"),
            ("a\nb\n", "a\nb"),
            ("a\nb", "a\nb\n"),
        ],
    )
    def test_applying_its_diff_reproduces_the_new_text(
        self, old: str, new: str, tmp_path: pathlib.Path
    ) -> None:
        export = tmp_path / "export"
        export.mkdir()
        (export / "app.py").write_text(old)
        destination = tmp_path / "patched"

        apply_patch(unified("app.py", old, new), str(export), str(destination), settings())

        assert (destination / "app.py").read_text() == new

    def test_several_files_in_one_diff(self, tmp_path: pathlib.Path) -> None:
        export = tmp_path / "export"
        export.mkdir()
        (export / "one.py").write_text("a = 1\n")
        (export / "two.py").write_text("b = 2\n")
        destination = tmp_path / "patched"
        diff = unified("one.py", "a = 1\n", "a = 11\n") + unified("two.py", "b = 2\n", "b = 22\n")

        changed = apply_patch(diff, str(export), str(destination), settings())

        assert set(changed) == {"one.py", "two.py"}
        assert (destination / "one.py").read_text() == "a = 11\n"
        assert (destination / "two.py").read_text() == "b = 22\n"


class TestCreationAndDeletion:
    def test_a_new_file_is_written(self, export: pathlib.Path, destination: pathlib.Path) -> None:
        diff = (
            "--- /dev/null\n+++ b/tests/test_add.py\n@@ -0,0 +1,2 @@\n"
            "+def test_add():\n+    assert True\n"
        )

        changed = apply_patch(diff, str(export), str(destination), settings())

        assert changed == ("tests/test_add.py",)
        assert (destination / "tests" / "test_add.py").read_text().startswith("def test_add")

    def test_creating_a_file_that_exists_is_refused(
        self, export: pathlib.Path, destination: pathlib.Path
    ) -> None:
        diff = "--- /dev/null\n+++ b/app.py\n@@ -0,0 +1,1 @@\n+x = 1\n"

        with refuses(Refusal.FILE_EXISTS):
            apply_patch(diff, str(export), str(destination), settings())

    def test_a_deletion_removes_the_file(
        self, export: pathlib.Path, destination: pathlib.Path
    ) -> None:
        diff = "--- a/README.md\n+++ /dev/null\n@@ -1,1 +0,0 @@\n-# widgets\n"

        changed = apply_patch(diff, str(export), str(destination), settings())

        assert changed == ("README.md",)
        assert not (destination / "README.md").exists()

    def test_patching_a_file_that_is_not_there_is_refused(
        self, export: pathlib.Path, destination: pathlib.Path
    ) -> None:
        diff = unified("absent.py", "x = 1\n", "x = 2\n")

        with refuses(Refusal.MISSING_FILE):
            apply_patch(diff, str(export), str(destination), settings())


class TestMalformedInput:
    def test_a_header_with_no_counterpart(self) -> None:
        with refuses(Refusal.MALFORMED):
            parse_patch("--- a/app.py\n@@ -1 +1 @@\n-x\n+y\n", settings())

    def test_an_unreadable_hunk_header(self) -> None:
        with refuses(Refusal.MALFORMED):
            parse_patch("--- a/app.py\n+++ b/app.py\n@@ nonsense @@\n-x\n+y\n", settings())

    def test_a_file_header_with_no_hunks(self) -> None:
        with refuses(Refusal.MALFORMED):
            parse_patch("--- a/app.py\n+++ b/app.py\n", settings())

    def test_text_that_is_not_a_diff(self) -> None:
        with refuses(Refusal.MALFORMED):
            parse_patch("Here is the patch you asked for:\n\nJust change the sign.\n", settings())

    def test_a_line_that_belongs_to_no_category(self) -> None:
        diff = "--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,2 @@\n-x = 1\n?what is this\n+x = 2\n"

        with refuses(Refusal.MALFORMED):
            parse_patch(diff, settings())

    def test_a_file_created_and_deleted_at_once(self) -> None:
        with refuses(Refusal.MALFORMED):
            parse_patch("--- /dev/null\n+++ /dev/null\n@@ -0,0 +1 @@\n+x\n", settings())

    def test_a_truncated_hunk(self) -> None:
        """The header promised more lines than arrived.

        Applying it means writing a file the diff never fully described -- which is precisely
        what a model producing a diff near its output limit generates.
        """
        diff = "--- a/app.py\n+++ b/app.py\n@@ -1,5 +1,5 @@\n-x = 1\n+x = 2\n"

        with refuses(Refusal.TRUNCATED):
            parse_patch(diff, settings())


class TestTheCaps:
    def test_too_many_files(self) -> None:
        diff = "".join(unified(f"f{n}.py", "a\n", "b\n") for n in range(6))

        with refuses(Refusal.TOO_MANY_FILES):
            parse_patch(diff, settings(diff_max_files=3))

    def test_too_many_hunks(self) -> None:
        old = "".join(f"line {n}\n" for n in range(60))
        new = "".join(f"line {n}\n" if n % 10 else f"changed {n}\n" for n in range(60))

        with refuses(Refusal.TOO_MANY_HUNKS):
            parse_patch(unified("app.py", old, new), settings(diff_max_hunks=2))

    def test_too_many_bytes(self) -> None:
        # Checked before anything is parsed: a forty-megabyte diff should cost a length check.
        diff = unified("app.py", "a\n", "b\n" * 2000)

        with refuses(Refusal.TOO_LARGE):
            parse_patch(diff, settings(diff_max_bytes=128))


class TestContentThatCannotBeReviewed:
    @pytest.mark.parametrize(
        "diff",
        [
            "--- a/logo.png\n+++ b/logo.png\nGIT binary patch\nliteral 120\n",
            "Binary files a/logo.png and b/logo.png differ\n",
        ],
    )
    def test_binary_content_is_refused(self, diff: str) -> None:
        # A binary hunk cannot be reviewed by reading it, and reading it is the only review
        # this system performs.
        with refuses(Refusal.BINARY):
            parse_patch(diff, settings())

    @pytest.mark.parametrize(
        "marker", ["old mode 100644", "new mode 100755", "new file mode 100755"]
    )
    def test_a_mode_change_is_refused(self, marker: str) -> None:
        # An executable bit is a change nobody reading the diff's text would notice.
        diff = f"diff --git a/app.py b/app.py\n{marker}\n--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-x\n+y\n"

        with refuses(Refusal.MODE_CHANGE):
            parse_patch(diff, settings())


class TestWhereAPatchMayLand:
    @pytest.mark.parametrize(
        "path",
        ["../outside.py", "pkg/../../outside.py", "a/../../etc/passwd"],
    )
    def test_traversal_is_refused(self, path: str, export: pathlib.Path) -> None:
        with refuses(Refusal.PATH_TRAVERSAL):
            check_path(path, export)

    @pytest.mark.parametrize(
        "path",
        ["/etc/passwd", "/tmp/x.py", "C:/Windows/x.py"],  # noqa: S108 -- diff paths, not host paths
    )
    def test_an_absolute_path_is_refused(self, path: str, export: pathlib.Path) -> None:
        with refuses(Refusal.ABSOLUTE_PATH):
            check_path(path, export)

    def test_a_name_containing_two_dots_is_fine(self, export: pathlib.Path) -> None:
        # Checked on the segments, not with `in`. A file named `a..b.py` is perfectly safe,
        # and refusing it would be a parser being clever instead of correct.
        check_path("a..b.py", export)

    def test_a_path_through_a_symlink_is_refused(self, export: pathlib.Path) -> None:
        """Every component, not just the last.

        A repository containing `config -> /etc` turns `config/passwd` into a write outside
        the tree without a single `..` in the path, and a resolved-path check passes it
        because the link resolves wherever it points.
        """
        (export / "config").symlink_to("/etc")

        with refuses(Refusal.SYMLINK):
            check_path("config/passwd", export)

    def test_a_symlinked_file_itself_is_refused(self, export: pathlib.Path) -> None:
        (export / "link.py").symlink_to(export / "app.py")

        with refuses(Refusal.SYMLINK):
            check_path("link.py", export)


class TestWhatMayNotBeChanged:
    @pytest.mark.parametrize(
        "path",
        [
            ".github/workflows/ci.yml",
            ".circleci/config.yml",
            ".gitlab-ci.yml",
            "Jenkinsfile",
            "Dockerfile",
            "Dockerfile.prod",
            "docker-compose.yml",
            "Makefile",
            ".gitmodules",
            ".git/config",
        ],
    )
    def test_anything_that_decides_what_runs(self, path: str, export: pathlib.Path) -> None:
        # A patch here is a patch to the thing that would review the patch.
        with refuses(Refusal.DENYLISTED):
            check_path(path, export)

    @pytest.mark.parametrize(
        "path", [".env", ".env.production", "server.pem", "tls.key", "id_rsa", ".netrc"]
    )
    def test_anything_that_holds_a_credential(self, path: str, export: pathlib.Path) -> None:
        with refuses(Refusal.DENYLISTED):
            check_path(path, export)

    @pytest.mark.parametrize(
        "path",
        [
            "requirements.txt",
            "requirements-dev.txt",
            "requirements.in",
            "pyproject.toml",
            "setup.py",
            "poetry.lock",
            "uv.lock",
            "Pipfile",
        ],
    )
    def test_a_dependency_change_gets_its_own_reason(self, path: str, export: pathlib.Path) -> None:
        """Not merely "not modifiable".

        Verification runs against the `/deps` directory built from the original declaration,
        so such a patch could not be honestly verified: the tests would pass or fail against
        dependencies the patch did not ask for. Saying what is required tells the author what
        to do.
        """
        with refuses(Refusal.DEPENDENCY_CHANGE):
            check_path(path, export)

    def test_an_ordinary_source_file_is_allowed(self, export: pathlib.Path) -> None:
        check_path("app.py", export)
        check_path("pkg/util.py", export)
        check_path("tests/test_new.py", export)


class TestContextMustMatch:
    def test_a_hunk_describing_a_different_file_is_refused(
        self, export: pathlib.Path, destination: pathlib.Path
    ) -> None:
        """No fuzz and no offset search.

        `patch` will apply a hunk a few lines from where it claims to belong, which is a fine
        default for a person reviewing the result and a bad one here: the diff was written
        against a file the model was shown, and if the file is not that file the safe answer
        is to stop.
        """
        diff = unified("app.py", "something else entirely\n", "and its replacement\n")

        with refuses(Refusal.CONTEXT_MISMATCH):
            apply_patch(diff, str(export), str(destination), settings())

    def test_a_hunk_starting_past_the_end_is_refused(
        self, export: pathlib.Path, destination: pathlib.Path
    ) -> None:
        diff = "--- a/README.md\n+++ b/README.md\n@@ -500,1 +500,1 @@\n-# widgets\n+# gadgets\n"

        with refuses(Refusal.CONTEXT_MISMATCH):
            apply_patch(diff, str(export), str(destination), settings())

    def test_the_failure_does_not_quote_either_side(
        self, export: pathlib.Path, destination: pathlib.Path
    ) -> None:
        # The file is the repository's and the patch is the model's, and this message is
        # published.
        diff = unified("app.py", "something else entirely\n", "and its replacement\n")

        with pytest.raises(UnsafePatchError) as caught:
            apply_patch(diff, str(export), str(destination), settings())

        assert "something else entirely" not in str(caught.value.context)
        assert "and its replacement" not in str(caught.value.context)


class TestTheGate:
    """The two claims this phase is judged on."""

    def test_every_refusal_has_a_test(self) -> None:
        """Checked by the suite, not by whoever last read the module.

        Read out of this file's own source rather than collected while it runs, so the check
        holds however the tests are ordered or filtered -- a runtime set makes this test pass
        or fail depending on what else ran first, which is the least useful possible gate.

        That a named branch is genuinely reachable is covered by `refuses` itself: it asserts
        the exact reason, so a case naming a branch the code cannot produce fails on its own.
        """
        source = pathlib.Path(__file__).read_text(encoding="utf-8")
        named = {str(reason) for reason in Refusal if f"refuses(Refusal.{reason.name})" in source}

        untested = {str(reason) for reason in Refusal} - named

        assert untested == set(), f"no test names: {sorted(untested)}"

    @pytest.mark.parametrize(
        "diff",
        [
            "--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,2 @@\n def add(a, b):\n-    return a - b\n+    return a + b\n",
            "--- a/README.md\n+++ /dev/null\n@@ -1,1 +0,0 @@\n-# widgets\n",
            "--- /dev/null\n+++ b/new.py\n@@ -0,0 +1,1 @@\n+x = 1\n",
            "--- a/../escape.py\n+++ b/../escape.py\n@@ -1 +1 @@\n-x\n+y\n",
            "--- a/.github/workflows/ci.yml\n+++ b/.github/workflows/ci.yml\n@@ -1 +1 @@\n-x\n+y\n",
            "--- a/requirements.txt\n+++ b/requirements.txt\n@@ -1 +1 @@\n-httpx\n+httpx==1.0\n",
            "--- a/app.py\n+++ b/app.py\n@@ -1,1 +1,1 @@\n-not what is there\n+something\n",
            "not a diff at all\n",
            "Binary files a/x.png and b/x.png differ\n",
        ],
    )
    def test_the_export_is_identical_afterwards(
        self, diff: str, export: pathlib.Path, destination: pathlib.Path
    ) -> None:
        """Whatever happened, the tree that was handed in is the tree that comes out.

        Not caution about bugs in this module: it is what makes the export's hash the fixed
        point everything else is compared against. A verification run has to be able to say
        "the same tree, plus this patch", and it cannot if the tree moved.
        """
        before = tree_hash(export)

        with contextlib.suppress(UnsafePatchError):
            apply_patch(diff, str(export), str(destination), settings())

        assert tree_hash(export) == before
