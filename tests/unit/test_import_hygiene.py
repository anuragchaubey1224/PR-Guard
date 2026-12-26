"""Layering and per-process import weight are budgets, so they are tested like budgets.

Two rules from the architecture meet here:

* **Layering.** An agent node asks for a sandbox through a Protocol in `app.core.ports`;
  it must not reach for `app.sandbox.docker_runner` and drag the Docker client in with it.
* **Memory.** The 1 GB host budget gives the API about 90 MB and the worker about 120 MB.
  Those numbers only hold if the API never imports Docker, LangGraph or the agent code, and
  the worker never imports FastAPI.

The static checks read module-level imports, which are what actually cost resident memory
at import time; imports inside a function body and inside `if TYPE_CHECKING:` are ignored
because neither runs when the module is loaded. One runtime check confirms the static
conclusion against the real interpreter, which is what catches a weight arriving through a
transitive dependency.
"""

import ast
import pathlib
import subprocess
import sys

import pytest

pytestmark = pytest.mark.unit

REPO_ROOT = pathlib.Path(__file__).parents[2]
APP_ROOT = REPO_ROOT / "app"


def _module_name(path: pathlib.Path) -> str:
    relative = path.relative_to(REPO_ROOT).with_suffix("")
    parts = list(relative.parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _modules_under(package: str) -> set[str]:
    directory = REPO_ROOT / pathlib.Path(*package.split("."))
    return {_module_name(path) for path in directory.rglob("*.py")}


def _module_path(module: str) -> pathlib.Path | None:
    base = REPO_ROOT / pathlib.Path(*module.split("."))
    for candidate in (base.with_suffix(".py"), base / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


def _is_type_checking(test: ast.expr) -> bool:
    if isinstance(test, ast.Name):
        return test.id == "TYPE_CHECKING"
    return isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"


def _import_time_nodes(body: list[ast.stmt]) -> list[ast.stmt]:
    """Statements that execute when the module is imported."""
    collected: list[ast.stmt] = []
    for node in body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue  # a function body runs when called, not when imported
        if isinstance(node, ast.If) and _is_type_checking(node.test):
            continue  # type-only imports cost nothing at runtime
        collected.append(node)
        for field in ("body", "orelse", "finalbody"):
            inner = getattr(node, field, None)
            if isinstance(inner, list):
                collected.extend(_import_time_nodes(inner))
    return collected


def _direct_imports(module: str) -> set[str]:
    path = _module_path(module)
    if path is None:
        return set()
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in _import_time_nodes(tree.body):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            imported.add(node.module)
            # `from app.sandbox import docker_runner` names a module, not an attribute, so
            # it must be resolved: recording only `app.sandbox` would let the import form
            # decide whether the rule applies.
            for alias in node.names:
                submodule = f"{node.module}.{alias.name}"
                if _module_path(submodule) is not None:
                    imported.add(submodule)
    return imported


def closure(*roots: str) -> set[str]:
    """Every module reachable from `roots` by following application imports."""
    seen: set[str] = set()
    pending = list(roots)
    while pending:
        module = pending.pop()
        if module in seen:
            continue
        seen.add(module)
        for imported in _direct_imports(module):
            if imported.startswith("app.") or imported == "app":
                pending.append(imported)
            else:
                seen.add(imported)
    return seen


def third_party(modules: set[str]) -> set[str]:
    """Distribution packages in a closure, excluding the standard library and `app`."""
    return {
        module.split(".")[0]
        for module in modules
        if not module.startswith("app") and module.split(".")[0] not in sys.stdlib_module_names
    }


API_SURFACE = ("app.main", *sorted(_modules_under("app.api")))
WORKER_SURFACE = tuple(sorted(_modules_under("app.worker")))
AGENT_SURFACE = tuple(sorted(_modules_under("app.agent")))
CORE_SURFACE = tuple(sorted(_modules_under("app.core")))


class TestSurfacesAreDiscovered:
    """A graph test that silently walks nothing would pass forever."""

    def test_every_surface_has_modules(self) -> None:
        assert len(API_SURFACE) >= 4
        assert len(WORKER_SURFACE) >= 4
        assert len(AGENT_SURFACE) >= 6
        assert len(CORE_SURFACE) >= 6

    def test_the_whole_package_is_reachable_for_inspection(self) -> None:
        assert _module_path("app.sandbox.docker_runner") is not None
        assert _direct_imports("app.core.config") >= {"app.core.exceptions"}


class TestApiProcess:
    def test_does_not_import_the_heavy_runtime_packages(self) -> None:
        assert third_party(closure(*API_SURFACE)).isdisjoint(
            {"docker", "langgraph", "langchain_core", "arq"}
        )

    @pytest.mark.parametrize("forbidden", ["app.agent", "app.sandbox", "app.worker"])
    def test_does_not_import_other_layers(self, forbidden: str) -> None:
        reached = {
            m for m in closure(*API_SURFACE) if m == forbidden or m.startswith(f"{forbidden}.")
        }
        assert reached == set(), f"API surface reaches {sorted(reached)}"


class TestWorkerProcess:
    def test_does_not_import_the_web_framework(self) -> None:
        assert third_party(closure(*WORKER_SURFACE)).isdisjoint({"fastapi", "uvicorn", "starlette"})

    def test_does_not_import_the_http_api(self) -> None:
        reached = {m for m in closure(*WORKER_SURFACE) if m.startswith("app.api")}
        assert reached == set()


class TestAgentLayer:
    @pytest.mark.parametrize(
        "forbidden",
        ["app.sandbox.docker_runner", "app.services.github_client", "app.db"],
    )
    def test_nodes_depend_on_ports_not_implementations(self, forbidden: str) -> None:
        # Agents receive no shell, no Docker client and no GitHub write access. Reaching an
        # implementation module is how that guarantee would quietly be lost.
        reached = {
            m for m in closure(*AGENT_SURFACE) if m == forbidden or m.startswith(f"{forbidden}.")
        }
        assert reached == set(), f"agent layer reaches {sorted(reached)}"


class TestCoreLayer:
    def test_core_is_the_bottom_layer(self) -> None:
        upper = {"app.api", "app.db", "app.worker", "app.sandbox", "app.agent", "app.services"}
        reached = {
            module
            for module in closure(*CORE_SURFACE)
            if any(module == layer or module.startswith(f"{layer}.") for layer in upper)
        }
        assert reached == set(), f"app.core reaches {sorted(reached)}"

    def test_ports_depend_on_nothing(self) -> None:
        # The whole point of app.core.ports: a consumer can import an interface without
        # importing its implementation, so the module itself must stay empty of imports.
        imports = _direct_imports("app.core.ports")
        assert third_party({*imports}) == set()
        assert {i for i in imports if i.startswith("app.")} == set()


class TestAgainstTheRealInterpreter:
    """Static analysis can be fooled by a transitive import; the interpreter cannot."""

    @staticmethod
    def loaded_after_importing(modules: tuple[str, ...], candidates: tuple[str, ...]) -> set[str]:
        """Import a whole surface in a fresh interpreter and report what came with it."""
        script = (
            "import importlib, sys\n"
            f"for name in {modules!r}:\n"
            "    importlib.import_module(name)\n"
            f"print(','.join(m for m in {candidates!r} if m in sys.modules))\n"
        )
        # argv is fully controlled here and no shell is involved.
        result = subprocess.run(  # noqa: S603
            [sys.executable, "-c", script],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=120,
            check=True,
        )
        return {name for name in result.stdout.strip().split(",") if name}

    def test_every_module_can_actually_be_imported(self) -> None:
        """The cheapest possible breakage, and the one static checks walk straight past.

        Neither ruff nor mypy imports a module, so anything that fails at import time -- a
        model whose field constraints the validation engine refuses to compile, for one --
        passes both and then fails on the first request. One subprocess, because importing
        every layer in this one would defeat the surface checks above.
        """
        modules = tuple(sorted(_modules_under("app")))
        script = (
            "import importlib\n"
            "failed = []\n"
            f"for name in {modules!r}:\n"
            "    try:\n"
            "        importlib.import_module(name)\n"
            "    except Exception as error:\n"
            "        failed.append(f'{name}: {type(error).__name__}: {error}')\n"
            "print('\\n'.join(failed))\n"
        )
        # argv is fully controlled here and no shell is involved.
        result = subprocess.run(  # noqa: S603
            [sys.executable, "-c", script],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=120,
            check=True,
        )
        assert result.stdout.strip() == "", f"modules failed to import:\n{result.stdout}"

    def test_api_surface_stays_light(self) -> None:
        # The whole surface, not just the entry module: until main.py registers routers,
        # importing app.main alone would prove nothing about the route modules.
        assert (
            self.loaded_after_importing(API_SURFACE, ("docker", "langgraph", "langchain_core"))
            == set()
        )

    def test_worker_surface_does_not_load_the_web_framework(self) -> None:
        assert self.loaded_after_importing(WORKER_SURFACE, ("fastapi", "uvicorn")) == set()
