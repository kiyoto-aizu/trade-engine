"""依存の境界（詳細設計20 6章・11章）を AST で検査する。

- domain/swing は、純粋な計算に使う標準ライブラリと domain/swing 自身だけを import し、I/O の組み込み関数を呼ばない。
- src 配下の swing パッケージは、旧方式（デイトレード）のコードを import しない。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
DOMAIN_SWING_PACKAGE = "src.domain.swing"

DOMAIN_ALLOWED_STDLIB = frozenset(
    {
        "__future__",
        "collections",
        "collections.abc",
        "dataclasses",
        "datetime",
        "decimal",
        "enum",
        "fractions",
        "functools",
        "itertools",
        "math",
        "operator",
        "struct",
        "typing",
    }
)
FORBIDDEN_BUILTIN_CALLS = frozenset({"open", "print", "input", "exec", "eval", "compile", "__import__", "breakpoint"})
LEGACY_MODULES = (
    "src.application.trading_usecase",
    "src.application.backtest_usecase",
    "src.application.backtest_execution_usecase",
    "src.domain.rules",
    "src.domain.models",
    "src.infrastructure.paper.paper_order_client",
    "src.infrastructure.kabu.send_order",
)


def package_of(path: Path) -> str:
    return ".".join(path.relative_to(ROOT).with_suffix("").parts[:-1])


def _resolve(node: ast.ImportFrom, package: str) -> str:
    if not node.level:
        return node.module or ""
    parts = package.split(".")
    base = parts[: len(parts) - (node.level - 1)]
    return ".".join([*base, node.module] if node.module else base)


def _imports(tree: ast.AST, package: str) -> list[tuple[str, list[str]]]:
    """(import 元のモジュール, そこから取り込む名前) の一覧。"""
    found: list[tuple[str, list[str]]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend((alias.name, []) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            found.append((_resolve(node, package), [alias.name for alias in node.names]))
    return found


def find_domain_violations(source: str, package: str) -> list[str]:
    tree = ast.parse(source)
    violations = [
        f"import {module}"
        for module, _ in _imports(tree, package)
        if module not in DOMAIN_ALLOWED_STDLIB
        and module != DOMAIN_SWING_PACKAGE
        and not module.startswith(DOMAIN_SWING_PACKAGE + ".")
    ]
    violations.extend(
        f"call {node.func.id}"
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in FORBIDDEN_BUILTIN_CALLS
    )
    return violations


def find_legacy_imports(source: str, package: str) -> list[str]:
    targets: list[str] = []
    for module, names in _imports(ast.parse(source), package):
        targets.append(module)
        targets.extend(f"{module}.{name}" for name in names)
    return [
        target
        for target in targets
        if any(target == legacy or target.startswith(legacy + ".") for legacy in LEGACY_MODULES)
    ]


DOMAIN_FILES = sorted((SRC / "domain" / "swing").glob("*.py"))
SWING_FILES = sorted(path for path in SRC.rglob("*.py") if "swing" in path.relative_to(SRC).parts[:-1])


def test_swing_files_are_found():
    assert {path.name for path in DOMAIN_FILES} >= {
        "models.py",
        "price_adjustment.py",
        "indicators.py",
        "universe.py",
        "signal_rules.py",
        "tick_size.py",
        "price_limit.py",
        "sizing.py",
    }
    assert set(DOMAIN_FILES) <= set(SWING_FILES)


@pytest.mark.parametrize("path", DOMAIN_FILES, ids=lambda path: path.name)
def test_domain_swing_has_no_external_dependency_or_io(path):
    assert find_domain_violations(path.read_text(encoding="utf-8"), package_of(path)) == []


@pytest.mark.parametrize("path", SWING_FILES, ids=lambda path: str(path.relative_to(SRC)))
def test_swing_packages_do_not_import_legacy_code(path):
    assert find_legacy_imports(path.read_text(encoding="utf-8"), package_of(path)) == []


@pytest.mark.parametrize(
    "source",
    [
        "import os",
        "import pandas",
        "from pathlib import Path",
        "from src.infrastructure.persistence import storage",
        "from src.application.jquants_canonical_input import JQuantsCanonicalInputUseCase",
        "from src.config import config",
        "from src.domain.volatility import DailyBar",
        "from .. import rules",
        "open('state.json')",
        "print('x')",
    ],
)
def test_domain_checker_detects_violations(source):
    assert find_domain_violations(source, DOMAIN_SWING_PACKAGE)


def test_domain_checker_accepts_pure_stdlib_and_own_package():
    source = "from decimal import Decimal\nfrom src.domain.swing.models import DailyBar\nfrom . import tick_size\n"
    assert find_domain_violations(source, DOMAIN_SWING_PACKAGE) == []


@pytest.mark.parametrize(
    "source",
    [
        "from src.application import trading_usecase",
        "from src.application.trading_usecase import TradingUseCase",
        "import src.domain.rules",
        "from src.domain.models import MinuteBar",
        "from ...infrastructure.kabu import send_order",
    ],
)
def test_legacy_checker_detects_legacy_imports(source):
    assert find_legacy_imports(source, "src.application.swing")


def test_legacy_checker_accepts_shared_infrastructure():
    source = "from src.application.jquants_canonical_input import JQuantsCanonicalInputUseCase\n"
    assert find_legacy_imports(source, "src.application.swing") == []
