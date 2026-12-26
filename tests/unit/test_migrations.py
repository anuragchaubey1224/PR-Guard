"""The migration history is read as data, so it cannot quietly diverge from the models.

A migration that applies cleanly but creates a different schema than the models declare is
the failure these tests exist to prevent, and it is cheap to check: the revision files are
parsed rather than executed, so no database is needed.

Whether a migration *runs* -- upgrade, downgrade, and no remaining diff against the models
-- is verified against a real server in the integration tier.
"""

import ast
import pathlib

import pytest

from app.db.models import Base

pytestmark = pytest.mark.unit

VERSIONS = pathlib.Path(__file__).parents[2] / "alembic" / "versions"
REVISION_FILES = sorted(VERSIONS.glob("*.py"))


def _module(path: pathlib.Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def _assigned_string(tree: ast.Module, name: str) -> str | None:
    """The value of a module-level `name: str = "..."` assignment."""
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            target, assigned = node.target.id, node.value
        elif isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            target, assigned = node.targets[0].id, node.value
        else:
            continue
        if target == name and isinstance(assigned, ast.Constant):
            return assigned.value if isinstance(assigned.value, str) else None
    return None


def _upgrade_table_calls(tree: ast.Module) -> tuple[set[str], set[str]]:
    """Tables created and dropped by `upgrade()`, ignoring `downgrade()` entirely."""
    created: set[str] = set()
    dropped: set[str] = set()
    for node in tree.body:
        if not (isinstance(node, ast.FunctionDef) and node.name == "upgrade"):
            continue
        for call in (n for n in ast.walk(node) if isinstance(n, ast.Call)):
            function = call.func
            if not isinstance(function, ast.Attribute) or not call.args:
                continue
            first = call.args[0]
            if not isinstance(first, ast.Constant) or not isinstance(first.value, str):
                continue
            if function.attr == "create_table":
                created.add(first.value)
            elif function.attr == "drop_table":
                dropped.add(first.value)
            elif function.attr == "rename_table":
                pytest.fail("a table rename needs this test taught about it")
    return created, dropped


class TestHistory:
    def test_there_is_at_least_one_revision(self) -> None:
        assert REVISION_FILES, "no migrations found; the rest of this file would pass vacuously"

    def test_the_initial_revision_is_numbered_and_rooted(self) -> None:
        initial = VERSIONS / "0001_initial_schema.py"
        assert initial.is_file()
        tree = _module(initial)
        assert _assigned_string(tree, "revision") == "0001"
        assert _assigned_string(tree, "down_revision") is None

    def test_the_history_is_a_single_chain(self) -> None:
        revisions = {}
        for path in REVISION_FILES:
            tree = _module(path)
            identifier = _assigned_string(tree, "revision")
            assert identifier is not None, f"{path.name} declares no revision id"
            revisions[identifier] = _assigned_string(tree, "down_revision")

        roots = [rev for rev, parent in revisions.items() if parent is None]
        assert len(roots) == 1, f"expected one root revision, found {roots}"

        parents = [parent for parent in revisions.values() if parent is not None]
        assert len(parents) == len(set(parents)), (
            "a revision is branched: two children share a parent"
        )
        unknown = sorted(set(parents) - set(revisions))
        assert unknown == [], f"revisions point at missing parents: {unknown}"


class TestSchemaParity:
    def test_migrations_create_exactly_the_declared_tables(self) -> None:
        # Catches the common mistake directly: a model added without a migration, or a
        # migration for a table that no longer exists.
        created: set[str] = set()
        dropped: set[str] = set()
        for path in REVISION_FILES:
            table_created, table_dropped = _upgrade_table_calls(_module(path))
            created |= table_created
            dropped |= table_dropped

        assert created - dropped == set(Base.metadata.tables)
