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


def _printed_literals(path: pathlib.Path):
    """Every string constant in one module that is not a docstring.

    Docstrings are excluded deliberately: they are read from the file, which is
    UTF-8, and they carry 80 em-dashes that cost nothing. Only what can reach
    stdout is in scope.
    """
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    docstrings = {
        ast.get_docstring(node, clean=False)
        for node in ast.walk(tree)
        if isinstance(
            node, ast.Module | ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef
        )
    }
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value not in docstrings
    ]


ALL_MODULES = sorted(PACKAGE.glob("**/*.py"))


def test_the_literal_sweep_found_modules_to_read():
    """A glob matching nothing passes every parametrised test beneath it."""
    assert len(ALL_MODULES) > 20


@pytest.mark.parametrize("path", ALL_MODULES, ids=lambda p: p.name)
def test_no_printed_string_carries_a_character_the_console_cannot_encode(path):
    """This project's method is running a reader and reading its output.

    On a cp1252 console Python encodes U+2014 as the single byte 0x97, which is
    not valid UTF-8 - so the stream stops being text. CLAUDE.md records the
    consequence in the one place it hurt most: `predict --dry-run` appeared to
    report a single note when it was reporting nine, because grep saw the byte,
    called the stream binary and stopped. It was written up as "the system was
    right and the reading was wrong", which lets the code off - a reader whose
    output truncates under grep hides its own findings, and `predict` is the
    reader with the most notes to hide.

    The convention was already ASCII ` - ` almost everywhere. It had drifted in
    27 places across 8 modules with nothing to catch it, which is this
    codebase's most repeated shape: a rule written down and not enforced.
    """
    offenders = [
        (node.lineno, node.value)
        for node in _printed_literals(path)
        if any(ord(char) > 127 for char in node.value)
    ]

    assert not offenders, (
        f"{path.name} prints a character a cp1252 console cannot encode as "
        f"UTF-8: {offenders}"
    )


def test_no_function_in_the_package_is_referenced_nowhere_at_all():
    """The sweep CLAUDE.md credits with finding four defects, as a test.

    `explain` was built and had no caller. `unresolved_team_names` was a
    sentence in a docstring. `db.current_champion` said "the version currently
    driving picks" and nothing read it, so a promotion would have changed
    nothing while looking like it had. Each was found by running this sweep by
    hand, on a hunch, months apart.

    Referenced NOWHERE - not by src, not by tests - is the strict form, and it
    is the one with no false positives worth arguing about: a pydantic
    `@field_validator` is called by the framework rather than by name, and is
    excluded by the decorator check below.
    """
    import collections

    defined: dict[str, str] = {}
    references: collections.Counter[str] = collections.Counter()
    roots = [PACKAGE, pathlib.Path(__file__).parent]
    for path in [p for root in roots for p in root.glob("**/*.py")]:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                framework_called = any(
                    "validator" in ast.unparse(d) or "contextmanager" in ast.unparse(d)
                    for d in node.decorator_list
                )
                if (
                    path.is_relative_to(PACKAGE)
                    and not node.name.startswith("__")
                    and not framework_called
                ):
                    defined.setdefault(node.name, f"{path.name}:{node.lineno}")
            elif isinstance(node, ast.Name):
                references[node.id] += 1
            elif isinstance(node, ast.Attribute):
                references[node.attr] += 1
            elif isinstance(node, ast.alias):
                references[(node.asname or node.name).split(".")[-1]] += 1

    assert len(defined) > 200, "the sweep must actually have found the package"
    orphans = {name: where for name, where in defined.items() if not references[name]}

    assert not orphans, (
        "defined and referenced nowhere - either wire it up or delete it; a "
        f"guard nothing invokes is indistinguishable from one that found "
        f"nothing: {orphans}"
    )
