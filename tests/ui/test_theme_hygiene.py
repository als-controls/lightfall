"""Hard-coded colors in ``src/lightfall`` may only go away, never multiply.

Colors belong to the active theme: ``ThemeManager.colors`` (``primary``,
``surface``, ``border`` ...), ``palette(...)`` roles in stylesheets, or
``VisualizationColors`` for plots. A literal such as ``"#3f3f46"`` or
``"rgba(0, 0, 0, 80)"`` looks right in one theme and wrong in every other one,
which is how Islands ended up with light-grey bars on dark panels.

``theme_hygiene_baseline.txt`` lists, per module, how many color literals it
had when this check was introduced. The check fails when

- a module has more literals than its baseline entry (or a module without an
  entry has any), or
- the baseline is stale, i.e. a module now has fewer than listed. Lower the
  entry (or delete the line) so the improvement cannot regress; run the test
  with ``LIGHTFALL_WRITE_COLOR_BASELINE=1`` to rewrite the file from the tree.

Counted: hex colors (``#rgb``, ``#rrggbb``, ``#rrggbbaa``) and ``rgb(`` /
``rgba(`` inside string constants, f-strings included. Docstrings are not
counted. The baseline file is the only allowlist; there is no way to raise it.
"""

from __future__ import annotations

import ast
import os
import re
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[2] / "src" / "lightfall"
BASELINE = Path(__file__).with_name("theme_hygiene_baseline.txt")

HEX_COLOR = re.compile(r"(?<![0-9A-Za-z_&])#(?:[0-9A-Fa-f]{8}|[0-9A-Fa-f]{6}|[0-9A-Fa-f]{3})(?![0-9A-Za-z_])")
RGB_FUNC = re.compile(r"\brgba?\(")

WRITE_ENV = "LIGHTFALL_WRITE_COLOR_BASELINE"


def _docstring_nodes(tree: ast.AST) -> set[int]:
    """ids of the Constant nodes that are docstrings."""
    found: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                    and isinstance(body[0].value.value, str):
                found.add(id(body[0].value))
    return found


def count_color_literals(source: str) -> int:
    """Number of color literals in the string constants of ``source``."""
    tree = ast.parse(source)
    skip = _docstring_nodes(tree)
    total = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
            total += len(HEX_COLOR.findall(node.value)) + len(RGB_FUNC.findall(node.value))
    return total


def scan_tree(root: Path = SRC_DIR) -> dict[str, int]:
    """``{module path relative to src/lightfall: count}`` for modules with any literal."""
    counts: dict[str, int] = {}
    for path in sorted(root.rglob("*.py")):
        n = count_color_literals(path.read_text(encoding="utf-8"))
        if n:
            counts[path.relative_to(root).as_posix()] = n
    return counts


def read_baseline(path: Path = BASELINE) -> dict[str, int]:
    entries: dict[str, int] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        count, module = line.split(None, 1)
        entries[module] = int(count)
    return entries


def write_baseline(counts: dict[str, int], path: Path = BASELINE) -> None:
    lines = [
        "# Hard-coded color literals per module in src/lightfall (see tests/ui/test_theme_hygiene.py).",
        "# Entries may only be lowered or removed. Regenerate: LIGHTFALL_WRITE_COLOR_BASELINE=1 pytest tests/ui/test_theme_hygiene.py",
    ]
    lines += [f"{n:4d}  {module}" for module, n in sorted(counts.items())]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_no_new_hard_coded_colors():
    actual = scan_tree()
    if os.environ.get(WRITE_ENV):
        write_baseline(actual)
    baseline = read_baseline()

    grown = {
        module: (n, baseline.get(module, 0))
        for module, n in actual.items()
        if n > baseline.get(module, 0)
    }
    assert not grown, (
        "New hard-coded color literal(s); use the theme instead "
        "(ThemeManager.colors, palette(...) roles, VisualizationColors):\n"
        + "\n".join(f"  {module}: {n} (baseline {b})" for module, (n, b) in sorted(grown.items()))
    )

    stale = {
        module: (actual.get(module, 0), b)
        for module, b in baseline.items()
        if actual.get(module, 0) < b
    }
    assert not stale, (
        "Baseline is stale (fewer literals than listed); lower it so the gain sticks, "
        f"e.g. {WRITE_ENV}=1 pytest {Path(__file__).name}:\n"
        + "\n".join(f"  {module}: now {n}, baseline {b}" for module, (n, b) in sorted(stale.items()))
    )


def test_detector_counts_colors_not_docstrings():
    src = (
        '"""Module docstring mentioning #abcdef is not counted."""\n'
        "def f(x):\n"
        '    """Nor #123456 here."""\n'
        '    a = "color: #3f3f46; border: 1px solid #FFF"\n'
        '    b = f"background: rgba(0, 0, 0, {x})"\n'
        '    c = "rgb(1,2,3)"\n'
        '    d = "issue #1234 and #12 and &#xFEFF; are not colors"\n'
        "    return a, b, c, d\n"
    )
    assert count_color_literals(src) == 4


def test_baseline_covers_only_existing_modules():
    missing = [m for m in read_baseline() if not (SRC_DIR / m).exists()]
    assert not missing, f"baseline lists modules that no longer exist: {missing}"
