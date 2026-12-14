"""What pyproject.toml packages: every module a packaged module imports from this repo is
packaged too, so an installed smcp never fails with ModuleNotFoundError."""

import ast
import pathlib
import tomllib

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _packaged() -> list[str]:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text())
    return data["tool"]["setuptools"]["py-modules"]


def _repo_imports(module: str) -> set[str]:
    tree = ast.parse((ROOT / f"{module}.py").read_text())
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names.add(node.module.split(".")[0])
    return {n for n in names if (ROOT / f"{n}.py").exists()}


def test_packaged_modules_only_import_packaged_modules():
    packaged = set(_packaged())
    missing = {m: sorted(_repo_imports(m) - packaged) for m in sorted(packaged)}
    assert not {m: v for m, v in missing.items() if v}, missing


def test_the_mcp_modules_are_packaged():
    assert {"smcp_mcp_protocol", "smcp_mcp_ingress", "smcp_mcp_client", "smcp_mcp_bridge"} <= set(_packaged())
