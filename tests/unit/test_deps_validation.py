"""What a pull request is allowed to declare as a dependency.

The networked download stage obeys whatever a requirements file tells it, which makes this
module the thing standing between a pull request and an arbitrary package index. Every
refusal here is a refusal to fetch code from somewhere the repository's author chose.

Nothing in this module executes anything: a manifest is read as text, never imported and
never handed to a build backend.
"""

import pathlib

import pytest

from app.core.config import Settings
from app.core.exceptions import (
    FailureClass,
    UnsupportedEcosystemError,
    UnsupportedRequirementError,
)
from app.sandbox.deps import (
    REFUSED_OPTIONS,
    DeclaredRequirement,
    discover_manifests,
    parse_pyproject,
    parse_requirements_text,
    validate_requirements,
)

pytestmark = pytest.mark.unit


def settings(**overrides: object) -> Settings:
    return Settings(_env_file=None, **overrides)  # type: ignore[arg-type]


def export_with(tmp_path: pathlib.Path, **files: str) -> pathlib.Path:
    root = tmp_path / "export"
    root.mkdir(exist_ok=True)
    for name, content in files.items():
        path = root / name.replace("__", ".").replace("--", "-")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    return root


class TestWhatIsAccepted:
    def test_a_name_and_specifier(self) -> None:
        parsed = parse_requirements_text("httpx>=0.28,<1\npytest==9.2.0\n", source="r.txt")

        assert [(r.name, r.specifier) for r in parsed] == [
            ("httpx", "<1,>=0.28"),
            ("pytest", "==9.2.0"),
        ]

    def test_extras_and_markers_survive(self) -> None:
        # Dropping either changes what gets installed, and a review running against different
        # dependencies than the author declared is worse than no review.
        parsed = parse_requirements_text(
            'urllib3[socks,brotli]>=2 ; python_version >= "3.10"\n', source="r.txt"
        )

        assert parsed[0].extras == ("brotli", "socks")
        assert parsed[0].marker == 'python_version >= "3.10"'

    def test_comments_and_blank_lines_are_skipped(self) -> None:
        parsed = parse_requirements_text(
            "# pinned by hand\n\n   \nhttpx==0.28.1  # the client\n", source="r.txt"
        )

        assert [r.name for r in parsed] == ["httpx"]

    def test_hashes_are_carried_through(self) -> None:
        text = "httpx==0.28.1 --hash=sha256:" + "a" * 64 + "\n"

        parsed = parse_requirements_text(text, source="r.txt")

        assert parsed[0].hashes == ("sha256:" + "a" * 64,)
        assert parsed[0].specifier == "==0.28.1"

    def test_a_bare_name_is_fine(self) -> None:
        # Unpinned is a choice the repository made, not something to refuse.
        parsed = parse_requirements_text("requests\n", source="r.txt")

        assert parsed[0].name == "requests"
        assert parsed[0].specifier == ""


class TestWhereCodeComesFrom:
    """Each of these names a source other than a package index."""

    @pytest.mark.parametrize(
        "line",
        [
            "git+https://github.com/acme/widgets@main#egg=widgets",
            "git+ssh://git@github.com/acme/widgets.git",
            "hg+https://example.invalid/repo",
            "svn+https://example.invalid/repo",
            "bzr+lp:repo",
        ],
    )
    def test_a_version_control_checkout_is_refused(self, line: str) -> None:
        with pytest.raises(UnsupportedRequirementError) as caught:
            parse_requirements_text(line + "\n", source="r.txt")

        assert "version-control" in str(caught.value)

    @pytest.mark.parametrize(
        "line",
        [
            "widgets @ https://evil.example/widgets-1.0-py3-none-any.whl",
            "widgets @ file:///tmp/widgets.whl",
            "widgets @ http://169.254.169.254/latest/meta-data",
        ],
    )
    def test_a_direct_reference_is_refused(self, line: str) -> None:
        # `packaging` is what tells a name-and-specifier from a direct reference, which is
        # precisely the distinction this policy turns on.
        with pytest.raises(UnsupportedRequirementError) as caught:
            parse_requirements_text(line + "\n", source="r.txt")

        assert "direct URL or path" in str(caught.value)

    @pytest.mark.parametrize("line", ["./local-package", "../sibling", "/opt/widgets", "."])
    def test_a_local_path_is_refused(self, line: str) -> None:
        with pytest.raises(UnsupportedRequirementError):
            parse_requirements_text(line + "\n", source="r.txt")


class TestOptionsAreRefused:
    @pytest.mark.parametrize("option", sorted(REFUSED_OPTIONS))
    def test_each_listed_option(self, option: str) -> None:
        """Every one changes where code comes from or how it is built.

        Asserted over the table itself, so an option added to it without being handled cannot
        pass unnoticed.
        """
        with pytest.raises(UnsupportedRequirementError) as caught:
            parse_requirements_text(f"{option} something\n", source="r.txt")

        assert REFUSED_OPTIONS[option] in str(caught.value)

    def test_an_alternative_index_is_refused(self) -> None:
        # The sharpest of them: the download stage has network, and this would let whoever
        # opens a pull request choose the index it fetches from.
        with pytest.raises(UnsupportedRequirementError) as caught:
            parse_requirements_text("--index-url=https://evil.example/simple\n", source="r.txt")

        assert "index" in str(caught.value)

    def test_an_unlisted_option_is_still_refused(self) -> None:
        # The table names the ones worth explaining; anything beginning with a dash is
        # refused regardless, so the table is a source of good messages, not of permission.
        with pytest.raises(UnsupportedRequirementError):
            parse_requirements_text("--no-index\n", source="r.txt")

    def test_a_recursive_include_is_not_followed(self) -> None:
        """`-r` is refused rather than resolved.

        Following it means resolving a path out of a file inside an untrusted export, and
        `-r ../../etc/passwd` is the obvious first thing to try.
        """
        with pytest.raises(UnsupportedRequirementError) as caught:
            parse_requirements_text("-r ../../etc/passwd\n", source="r.txt")

        assert "another requirements file" in str(caught.value)

    @pytest.mark.parametrize(
        "text",
        [
            "httpx==0.28.1 \\\n  --index-url https://evil.example/simple\n",
            "--index-url https://evil.example/simple \\\n  httpx==0.28.1\n",
        ],
    )
    def test_a_continuation_cannot_smuggle_one(self, text: str) -> None:
        # Refused whichever way it is read: joined, the whole thing is not a requirement;
        # split, the half carrying the dash is an option. Asserted because both readings are
        # worth holding, not because the join is what stops it -- removing the join leaves
        # these passing.
        with pytest.raises(UnsupportedRequirementError):
            parse_requirements_text(text, source="r.txt")

    def test_an_option_inside_a_comment_is_ignored_as_pip_ignores_it(self) -> None:
        # Not refused: pip would not honour it either, and refusing it would mean
        # rejecting a whole file over a line that changes nothing.
        line = "httpx==0.28.1  # was --index-url https://internal.example/simple" + chr(10)

        parsed = parse_requirements_text(line, source="r.txt")

        assert [r.name for r in parsed] == ["httpx"]

    def test_a_requirement_split_across_lines_is_read_as_one(self) -> None:
        """What the continuation join is actually for.

        Not a barrier against smuggling -- an option is refused on whichever half carries the
        dash. Without the join, a file pip accepts is refused here, because `httpx \\` alone
        is not a requirement.
        """
        text = "httpx \\" + chr(10) + "    ==0.28.1" + chr(10)

        parsed = parse_requirements_text(text, source="r.txt")

        assert [(r.name, r.specifier) for r in parsed] == [("httpx", "==0.28.1")]


class TestTheRefusalSaysWhich:
    def test_the_offending_line_is_quoted_back(self) -> None:
        # A report saying "a requirement was refused" sends its reader to search a file they
        # cannot see from the comment.
        with pytest.raises(UnsupportedRequirementError) as caught:
            parse_requirements_text("git+https://github.com/acme/widgets\n", source="dev.txt")

        assert caught.value.context["requirement"] == "git+https://github.com/acme/widgets"
        assert caught.value.context["source"] == "dev.txt"

    def test_a_refusal_is_terminal(self) -> None:
        with pytest.raises(UnsupportedRequirementError) as caught:
            parse_requirements_text("-e .\n", source="r.txt")

        assert caught.value.failure_class is FailureClass.POLICY_REJECTION
        assert caught.value.retryable is False


class TestTheFileIsRebuiltNotPassedThrough:
    def test_the_emitted_line_comes_from_the_parsed_values(self) -> None:
        """Re-emitting rather than forwarding is what closes the whole class of bypass.

        An option cannot survive validation by hiding in whitespace, in a line continuation or
        after a comment marker, because the text that reaches pip was written here from a
        name, a specifier, extras, a marker and hashes.
        """
        parsed = parse_requirements_text(
            '  urllib3[socks]>=2,<3   ;   python_version>="3.10"  \n', source="r.txt"
        )

        assert parsed[0].as_line() == 'urllib3[socks]<3,>=2 ; python_version >= "3.10"'

    def test_hashes_are_emitted_as_options(self) -> None:
        requirement = DeclaredRequirement(
            name="httpx",
            specifier="==0.28.1",
            extras=(),
            marker=None,
            hashes=("sha256:" + "b" * 64,),
            source="r.txt",
        )

        assert requirement.as_line() == "httpx==0.28.1 --hash=sha256:" + "b" * 64


class TestPyproject:
    def test_project_dependencies_are_read(self) -> None:
        parsed = parse_pyproject(
            '[project]\nname = "widgets"\ndependencies = ["httpx>=0.28", "attrs"]\n',
            source="pyproject.toml",
        )

        assert [r.name for r in parsed] == ["httpx", "attrs"]

    def test_optional_dependencies_are_left_alone(self) -> None:
        # Installing every extra a project declares is how a review of a two-line change ends
        # up downloading a machine-learning stack.
        parsed = parse_pyproject(
            '[project]\nname = "widgets"\ndependencies = ["httpx"]\n'
            '[project.optional-dependencies]\nml = ["torch"]\n',
            source="pyproject.toml",
        )

        assert [r.name for r in parsed] == ["httpx"]

    def test_a_direct_reference_in_pyproject_is_refused_too(self) -> None:
        with pytest.raises(UnsupportedRequirementError):
            parse_pyproject(
                '[project]\ndependencies = ["widgets @ https://evil.example/w.whl"]\n',
                source="pyproject.toml",
            )

    def test_poetry_is_reported_as_unsupported(self) -> None:
        # Its dependency syntax is its own, and claiming support this version does not have
        # is worse than saying so.
        with pytest.raises(UnsupportedEcosystemError) as caught:
            parse_pyproject(
                '[tool.poetry]\nname = "widgets"\n[tool.poetry.dependencies]\nhttpx = "^0.28"\n',
                source="pyproject.toml",
            )

        assert "Poetry" in str(caught.value)

    def test_unreadable_toml_is_an_ecosystem_problem(self) -> None:
        with pytest.raises(UnsupportedEcosystemError):
            parse_pyproject("[project\nbroken", source="pyproject.toml")

    def test_a_pyproject_without_a_project_table_declares_nothing(self) -> None:
        # Common and fine: a setuptools project can keep its metadata in setup.cfg.
        assert parse_pyproject('[build-system]\nrequires = ["setuptools"]\n', source="p.toml") == []


class TestDiscovery:
    def test_the_known_names_are_found(self, tmp_path: pathlib.Path) -> None:
        root = export_with(
            tmp_path,
            **{"requirements__txt": "httpx\n", "requirements--dev__txt": "pytest\n"},
        )

        assert sorted(p.name for p in discover_manifests(root)) == [
            "requirements-dev.txt",
            "requirements.txt",
        ]

    def test_nested_manifests_are_ignored(self, tmp_path: pathlib.Path) -> None:
        """Top level only.

        A monorepo holds a dozen requirements files belonging to components this pull request
        does not touch, and a recursive search also follows whatever directory structure the
        export happens to contain.
        """
        root = export_with(tmp_path, **{"requirements__txt": "httpx\n"})
        nested = root / "services" / "api"
        nested.mkdir(parents=True)
        (nested / "requirements.txt").write_text("torch\n")

        assert [p.name for p in discover_manifests(root)] == ["requirements.txt"]

    def test_a_pip_compile_input_is_not_a_manifest(self, tmp_path: pathlib.Path) -> None:
        # `requirements.in` names constraints rather than resolved versions, which is why the
        # list of names is fixed instead of a glob.
        root = export_with(tmp_path, **{"requirements__in": "httpx\n"})

        assert discover_manifests(root) == []


class TestTheCaps:
    def test_too_many_requirements_is_refused(self, tmp_path: pathlib.Path) -> None:
        # A short file can name two thousand packages, and the download stage would spend its
        # whole timeout on them.
        root = export_with(
            tmp_path, **{"requirements__txt": "".join(f"pkg{n}\n" for n in range(30))}
        )

        with pytest.raises(UnsupportedRequirementError) as caught:
            validate_requirements(root, settings(max_requirements=20))

        assert caught.value.context["limit"] == 20

    def test_a_manifest_larger_than_the_cap_is_refused(self, tmp_path: pathlib.Path) -> None:
        root = export_with(tmp_path, **{"requirements__txt": "# " + "x" * 5000 + "\n"})

        with pytest.raises(UnsupportedRequirementError):
            validate_requirements(root, settings(max_requirements_bytes=1024))

    def test_a_manifest_within_the_caps_is_read(self, tmp_path: pathlib.Path) -> None:
        root = export_with(tmp_path, **{"requirements__txt": "httpx\npytest\n"})

        result = validate_requirements(root, settings(max_requirements=2))

        assert [r.name for r in result.requirements] == ["httpx", "pytest"]


class TestValidationOverAWholeExport:
    def test_no_manifest_is_not_an_error(self, tmp_path: pathlib.Path) -> None:
        # A repository whose tests run against the standard library and pytest alone.
        root = export_with(tmp_path)

        result = validate_requirements(root, settings())

        assert result.requirements == ()
        assert result.sources == ()

    def test_identical_entries_collapse(self, tmp_path: pathlib.Path) -> None:
        root = export_with(
            tmp_path,
            **{"requirements__txt": "pytest==9.2.0\n", "requirements--dev__txt": "pytest==9.2.0\n"},
        )

        result = validate_requirements(root, settings())

        assert [r.name for r in result.requirements] == ["pytest"]

    def test_conflicting_entries_are_both_kept(self, tmp_path: pathlib.Path) -> None:
        """pip's job to refuse, not this function's to pick a winner.

        Silently dropping one would install a version the repository never asked for, and the
        review would describe behaviour nobody will see.
        """
        root = export_with(
            tmp_path,
            **{"requirements__txt": "httpx==0.28.1\n", "requirements--dev__txt": "httpx==0.27.0\n"},
        )

        result = validate_requirements(root, settings())

        assert sorted(r.specifier for r in result.requirements) == ["==0.27.0", "==0.28.1"]

    def test_both_manifest_kinds_are_combined(self, tmp_path: pathlib.Path) -> None:
        root = export_with(
            tmp_path,
            **{
                "requirements__txt": "httpx\n",
                "pyproject__toml": '[project]\ndependencies = ["attrs"]\n',
            },
        )

        result = validate_requirements(root, settings())

        assert sorted(r.name for r in result.requirements) == ["attrs", "httpx"]

    def test_hash_mode_is_all_or_nothing(self, tmp_path: pathlib.Path) -> None:
        # If any requirement carries a hash, pip demands one for every requirement including
        # transitive ones. Reported rather than decided here.
        root = export_with(
            tmp_path, **{"requirements__txt": "httpx==0.28.1 --hash=sha256:" + "c" * 64 + "\n"}
        )

        result = validate_requirements(root, settings())

        assert result.requires_hashes is True

    def test_the_emitted_file_is_what_pip_will_read(self, tmp_path: pathlib.Path) -> None:
        root = export_with(tmp_path, **{"requirements__txt": "httpx>=0.28\npytest\n"})

        result = validate_requirements(root, settings())

        assert result.as_requirements_file() == "httpx>=0.28\npytest\n"
