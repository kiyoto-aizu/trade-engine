import json

import pytest

from src.entrypoints.run_swing_backtest import main


def test_cli_requires_synthetic_and_rejects_real_canonical(tmp_path):
    with pytest.raises(SystemExit):
        main(["--canonical-root", str(tmp_path), "--synthetic"])
    with pytest.raises(SystemExit):
        main(["--real-research"])

    assert main(["--synthetic", "--days", "140", "--symbols", "1"]) == 0


def test_cli_writes_only_aggregate_synthetic_output(capsys, tmp_path):
    output = tmp_path / "backtest.json"
    assert main([
        "--synthetic", "--days", "140", "--symbols", "1",
        "--output", str(output),
    ]) == 0
    summary = json.loads(output.read_text(encoding="utf-8"))
    assert summary["mode"] == "synthetic"
    assert summary["accepted_as_performance_result"] is False
    assert summary["days"] == 140
    assert "synthetic-" not in output.read_text(encoding="utf-8")
    assert "trade_count" in capsys.readouterr().out


def test_synthetic_cli_executes_at_least_one_trade(capsys):
    assert main(["--synthetic", "--days", "140", "--symbols", "1"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["trade_count"] > 0


@pytest.mark.parametrize("extra", [
    (),
    ("--symbols", "2"),
    ("--symbols", "1", "--days", "130", "--no-allow-d1-take-profit"),
    ("--symbols", "1", "--days", "130", "--no-allow-d10-morning-take-profit"),
])
def test_synthetic_cli_default_and_sensitivity_paths(extra):
    assert main(["--synthetic", *extra]) == 0
