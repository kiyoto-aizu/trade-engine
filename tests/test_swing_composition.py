import ast
from decimal import Decimal
from pathlib import Path

import pytest

from src.application.swing.composition import compose_paper
from src.domain.swing.safety import TradingMode
from src.infrastructure.paper.swing_paper_order_client import PaperBrokerState
from tests.test_swing_session_usecase import Steps


def arguments():
    return dict(
        mode=TradingMode.PAPER, state_mode=TradingMode.PAPER, enable_live_ordering=False,
        is_demo=True, cli_live=False, legacy_live=False,
        state=PaperBrokerState(Decimal("1000")), fee_rate=Decimal("0.00105"),
        steps_factory=lambda broker: Steps(), sleep=lambda _: None,
    )


def test_paper_composition_uses_only_in_memory_broker():
    composition = compose_paper(**arguments())
    assert composition.broker.snapshot().cash == Decimal("1000")


def test_live_guard_fails_before_creating_steps():
    created = []
    args = arguments()
    args.update(mode=TradingMode.LIVE, state_mode=TradingMode.LIVE, enable_live_ordering=True,
                is_demo=False, cli_live=True, legacy_live=False,
                steps_factory=lambda broker: created.append(broker))
    with pytest.raises(NotImplementedError):
        compose_paper(**args)
    assert created == []


def test_composition_does_not_import_live_order_modules():
    source = Path("src", "application", "swing", "composition.py").read_text(encoding="utf-8")
    imports = [node.module for node in ast.walk(ast.parse(source)) if isinstance(node, ast.ImportFrom)]
    assert all(not name or not name.startswith("src.infrastructure.kabu") for name in imports)
