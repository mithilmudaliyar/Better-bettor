"""Every CLI entry point, checked for the things only a CLI can get wrong.

`dashboard.py` shipped as the one CLI in the package that never called
`load_dotenv`, so the Section 18 dashboard could not reach the database from a
clean shell at all - it raised on the missing DSN before rendering a panel.
CLAUDE.md records why it survived in one line: "No test covers `main`".

These are static checks on purpose. Running sixteen `main`s would need a
database, a registry and a live board; asserting the shape of the entry point
needs none of those, and the defect was a shape.
"""

from __future__ import annotations

import ast
import importlib
import pathlib

import pytest

PACKAGE = pathlib.Path(__file__).resolve().parents[1] / "src" / "better_bettor"

CLI_MODULES = sorted(
    path
    for path in PACKAGE.glob("*.py")
    if any(
        isinstance(node, ast.FunctionDef) and node.name == "main"
        for node in ast.parse(path.read_text(encoding="utf-8")).body
    )
)


def test_the_sweep_found_the_entry_points_at_all():
    """A glob that matches nothing passes every parametrised test below it."""
    names = {path.stem for path in CLI_MODULES}
    assert {"dashboard", "predict", "service", "gate"} <= names
    assert len(CLI_MODULES) >= 15


@pytest.mark.parametrize("path", CLI_MODULES, ids=lambda p: p.stem)
def test_every_cli_loads_the_env_before_it_needs_a_secret(path):
    """Secrets live in .env (Section 22) and nothing else loads it.

    The call must pass an explicit path rather than rely on `load_dotenv()`
    finding one by walking up from the caller: these are invoked as
    `python -m better_bettor.<x>` from wherever the user happens to be, and a
    bare call resolves against the current directory.
    """
    source = path.read_text(encoding="utf-8")
    assert "load_dotenv" in source, f"{path.stem} cannot reach the database"
    assert "load_dotenv()" not in source, (
        f"{path.stem} loads .env relative to the caller's directory"
    )


@pytest.mark.parametrize("path", CLI_MODULES, ids=lambda p: p.stem)
def test_every_cli_returns_its_exit_code_to_the_shell(path):
    """`main` returning a status nothing passes to `sys.exit` is a status
    nobody can act on - which is exactly how `service status` came to print
    DEAD and exit 0, checkable by a human reading it and by nothing else.
    """
    source = path.read_text(encoding="utf-8")
    # Both idioms are in the package and both reach the shell.
    assert any(
        form in source for form in ("sys.exit(main(", "SystemExit(main(")
    ), f"{path.stem} computes an exit code the shell never sees"


@pytest.mark.parametrize("path", CLI_MODULES, ids=lambda p: p.stem)
def test_every_cli_can_at_least_start(path, capsys):
    """`--help` in-process, which is enough to catch what actually breaks here.

    Not a test of what the command does - a test that it can be reached at all.
    It exercises module import and argparse construction, and `dashboard`'s
    missing `load_dotenv` was exactly that class of defect one step further on:
    the command raised before rendering anything, and no test ran `main`.

    In-process rather than sixteen subprocesses, because the failure mode is an
    exception at import or parser-build time and a subprocess buys nothing but
    seconds.
    """
    module = importlib.import_module(f"better_bettor.{path.stem}")
    with pytest.raises(SystemExit) as exit_info:
        module.main(["--help"])
    assert exit_info.value.code == 0
    assert "usage:" in capsys.readouterr().out
