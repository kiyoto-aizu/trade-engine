from dataclasses import replace
from decimal import Decimal

import pytest

from src.domain.swing.models import (
    F2_PARAMS_V1,
    AdjustmentAnomalyKind,
    BreadthResult,
    ListedPeriod,
    ReasonCode,
    SignalMode,
    WindowSum,
)
from src.domain.swing.signal_rules import (
    ResearchSignalAccumulator,
    decide_candidates,
    is_breadth_satisfied,
    is_close_price_satisfied,
    is_sma_deviation_satisfied,
)
from src.domain.swing.tick_size import TickGroup
from tests.swing_builders import (
    build_input,
    build_market,
    candidate_closes,
    code,
    make_bars,
    make_business_days,
    make_master,
    make_bar,
)

D = Decimal
PRODUCTION = SignalMode.PRODUCTION
RESEARCH = SignalMode.RESEARCH
BOTH = [PRODUCTION, RESEARCH]
DAYS = make_business_days(70)
T = DAYS[-1]
CAND = code(1)


def market(last="90", previous="110", base="100", *, above=1, below=3):
    return build_market(DAYS, {CAND: candidate_closes(len(DAYS), last, previous, base)}, above=above, below=below)


def decide(bars, mode=PRODUCTION, days=DAYS, **kwargs):
    return decide_candidates(build_input(days, bars, mode=mode, **kwargs))


def candidate_codes(decision):
    return [candidate.code for candidate in decision.candidates]


def test_incremental_research_decisions_match_full_history():
    days = make_business_days(145)
    stocks = [code(number) for number in range(1, 7)]
    listed = tuple(
        ListedPeriod(stock[:4], days[0 if index != 4 else 20], days[115] if index == 5 else None)
        for index, stock in enumerate(stocks)
    )
    masters = tuple(make_master(stock, days[0]) for stock in stocks) + (
        make_master(stocks[0], days[90], scale="TOPIX Mid400"),
    )
    histories = {stock: [] for stock in stocks}
    incremental = ResearchSignalAccumulator(days)
    saw_candidate = False
    for index, day in enumerate(days):
        daily = []
        for number, stock in enumerate(stocks):
            if (index + number) % 17 == 0:
                continue
            price = "85" if number == 0 and index % 8 == 7 else "100"
            bar = make_bar(stock, day, price, turnover=None if index % 19 == 0 else "60000000")
            if (index + number) % 31 == 0:
                bar = replace(bar, adj_high=None)
            if (index + number) % 37 == 0:
                bar = replace(bar, adj_close=None)
            if number == 3 and index < 30:
                bar = replace(bar, close=None, adj_close=None)
            if number == 1 and index % 23 == 0:
                bar = replace(bar, adj_close=Decimal("98.7654321"))
            daily.append(bar)
            histories[stock].append(bar)
        incremental.advance(day, daily)
        expected = decide_candidates(build_input(
            days[:index + 1], histories, mode=RESEARCH,
            master_rows=masters, listed_periods=listed,
        ))
        actual = incremental.decide(master_rows=masters, listed_periods=listed)
        assert actual == expected
        saw_candidate |= bool(actual.candidates)
    assert saw_candidate


def test_incremental_research_rejects_missing_days_and_invalid_rows_without_advancing():
    days = make_business_days(2)
    incremental = ResearchSignalAccumulator(days)
    bar = make_bar(CAND, days[0], "100")
    with pytest.raises(ValueError, match="history is empty"):
        incremental.decide(master_rows=(), listed_periods=())
    with pytest.raises(ValueError, match="follow the calendar"):
        incremental.advance(days[1], ())
    with pytest.raises(ValueError, match="daily bar"):
        incremental.advance(days[0], (bar, bar))
    with pytest.raises(ValueError, match="daily bar"):
        incremental.advance(days[0], (replace(bar, date=days[1]),))
    incremental.advance(days[0], (bar,))
    incremental.advance(days[1], ())
    with pytest.raises(ValueError, match="follow the calendar"):
        incremental.advance(days[1], ())


# --- C4: 25日線乖離 ---------------------------------------------------------


@pytest.mark.parametrize("mode", BOTH)
@pytest.mark.parametrize(("last", "expected"), [("90", True), ("89.9", True), ("90.1", False)])
def test_c4_sma_deviation_boundary(mode, last, expected):
    decision = decide(market(last), mode)

    assert (candidate_codes(decision) == [CAND]) is expected


def test_c4_production_exact_minus_10_percent_uses_integer_multiples():
    decision = decide(market("90"), PRODUCTION)

    candidate = decision.candidates[0]
    assert candidate.sma == WindowSum(total=D("2500"), count=25)
    assert 10 * candidate.sma.count * candidate.adjusted_close == 9 * candidate.sma.total
    assert candidate.sma_deviation == pytest.approx(-0.10)


def test_c4_research_accepts_exact_minus_10_percent_like_float32_research():
    assert 90 / 100 - 1 > -0.10  # float64 だけで比べると不可になる

    decision = decide(market("90"), RESEARCH)

    assert candidate_codes(decision) == [CAND]


def test_c4_research_float_formula_differs_from_production_integer_comparison():
    bars = market(last="90.0000001", previous="109.9999999")

    assert candidate_codes(decide(bars, PRODUCTION)) == []
    assert candidate_codes(decide(bars, RESEARCH)) == [CAND]


def test_c4_production_uses_n_bars_when_fewer_than_25():
    sma = WindowSum(total=D("1000"), count=10)

    assert is_sma_deviation_satisfied(D("90"), sma, F2_PARAMS_V1, PRODUCTION)
    assert not is_sma_deviation_satisfied(D("90.1"), sma, F2_PARAMS_V1, PRODUCTION)


# --- C5: 市場全体の比率 -----------------------------------------------------


@pytest.mark.parametrize("mode", BOTH)
@pytest.mark.parametrize(
    ("above", "below", "expected"),
    [(2, 2, True), (4, 5, True), (3, 1, False), (5, 6, False)],
)
def test_c5_breadth_boundary(mode, above, below, expected):
    decision = decide(market(above=above, below=below), mode)

    assert decision.breadth == BreadthResult(above, 1 + above + below)
    assert decision.is_breadth_satisfied is expected
    assert (candidate_codes(decision) == [CAND]) is expected
    assert decision.no_trade_reason is None


@pytest.mark.parametrize("mode", BOTH)
@pytest.mark.parametrize(("numerator", "expected"), [(400, True), (401, False)])
def test_c5_breadth_comparison_at_exact_ratio(mode, numerator, expected):
    assert is_breadth_satisfied(BreadthResult(numerator, 1000), F2_PARAMS_V1, mode) is expected


def test_c5_breadth_requires_positive_denominator():
    with pytest.raises(ValueError):
        is_breadth_satisfied(BreadthResult(0, 0), F2_PARAMS_V1, PRODUCTION)


def test_breadth_numerator_uses_available_bars_for_new_listing():
    bars = market(above=0, below=3)
    newcomer = code(800)
    bars[newcomer] = make_bars(newcomer, DAYS[-3:], ["3000", "3000", "3010"])

    decision = decide(bars, PRODUCTION)

    assert decision.breadth == BreadthResult(1, 5)


# --- C6: 売買代金 -----------------------------------------------------------


@pytest.mark.parametrize("mode", BOTH)
@pytest.mark.parametrize(("last_turnover", "expected"), [("50000000", True), ("49999999", False)])
def test_c6_turnover_boundary_uses_latest_20_bars(mode, last_turnover, expected):
    bars = market()
    older = [replace(bar, turnover_value=D("0")) for bar in bars[CAND][:-20]]
    latest = [replace(bar, turnover_value=D("50000000")) for bar in bars[CAND][-20:]]
    latest[-1] = replace(latest[-1], turnover_value=D(last_turnover))
    bars[CAND] = older + latest

    decision = decide(bars, mode)

    assert (candidate_codes(decision) == [CAND]) is expected


def test_c6_missing_turnover_fails_in_production_but_is_skipped_in_research():
    bars = market()
    bars[CAND][-5] = replace(bars[CAND][-5], turnover_value=None)

    assert candidate_codes(decide(bars, PRODUCTION)) == []
    assert candidate_codes(decide(bars, RESEARCH)) == [CAND]


# --- C7: 価格 ---------------------------------------------------------------


@pytest.mark.parametrize("mode", BOTH)
@pytest.mark.parametrize(("last", "expected"), [("2000", True), ("2001", False)])
def test_c7_close_price_boundary(mode, last, expected):
    decision = decide(market(last=last, previous="2300", base="2300"), mode)

    assert (candidate_codes(decision) == [CAND]) is expected


@pytest.mark.parametrize("mode", BOTH)
def test_c7_requires_positive_close(mode):
    assert not is_close_price_satisfied(D("0"), F2_PARAMS_V1, mode)


# --- C3: 履歴 ---------------------------------------------------------------


@pytest.mark.parametrize("mode", BOTH)
@pytest.mark.parametrize(("bar_count", "expected"), [(60, True), (59, False)])
def test_c3_history_boundary(mode, bar_count, expected):
    bars = market()
    bars[CAND] = bars[CAND][-bar_count:]

    decision = decide(bars, mode)

    assert (candidate_codes(decision) == [CAND]) is expected


def test_c3_production_counts_only_bars_with_all_four_prices():
    bars = market()
    bars[CAND] = bars[CAND][-61:]
    bars[CAND][0] = replace(bars[CAND][0], high=None)
    bars[CAND][1] = replace(bars[CAND][1], low=None)

    assert candidate_codes(decide(bars, PRODUCTION)) == []


def test_c3_production_counts_window_but_research_counts_from_data_start():
    days = make_business_days(80)
    bars = build_market(days, {CAND: candidate_closes(len(days))})
    window = days[-50:]

    assert candidate_codes(decide(bars, PRODUCTION, days=window)) == []
    assert candidate_codes(decide(bars, RESEARCH, days=days)) == [CAND]


def test_c3_research_requires_complete_bar_on_signal_date():
    bars = market()
    bars[CAND][-1] = replace(bars[CAND][-1], adj_high=None)

    assert candidate_codes(decide(bars, RESEARCH)) == []


# --- C1・C2: 母集団・規模区分 -------------------------------------------------


@pytest.mark.parametrize("mode", BOTH)
def test_c2_scale_category_must_match_exactly(mode):
    decision = decide(market(), mode, scales={CAND: "TOPIX Small 2"})

    assert candidate_codes(decision) == []


def test_c2_topix500_candidate_gets_fine_tick_group():
    decision = decide(market(), PRODUCTION, scales={CAND: "TOPIX Mid400"})

    assert decision.candidates[0].tick_group is TickGroup.TOPIX500
    assert decision.candidates[0].scale_category == "TOPIX Mid400"


def test_c1_production_universe_excludes_stocks_outside_master_universe():
    bars = market()
    rows = [make_master(stock, T, market="0105" if stock == CAND else "0111") for stock in bars]

    decision = decide(bars, PRODUCTION, master_rows=rows)

    assert candidate_codes(decision) == []
    assert decision.universe_size == 4


def test_c1_research_universe_uses_listing_and_latest_master_before_signal_date():
    bars = market()
    rows = [make_master(stock, DAYS[-2]) for stock in bars]

    assert candidate_codes(decide(bars, RESEARCH, master_rows=rows)) == [CAND]
    assert decide(bars, PRODUCTION, master_rows=rows).no_trade_reason is ReasonCode.DATA_MASTER_MISSING


# --- NO_TRADE ---------------------------------------------------------------


def test_missing_master_is_no_trade_in_production():
    decision = decide(market(), PRODUCTION, master_rows=[])

    assert decision.no_trade_reason is ReasonCode.DATA_MASTER_MISSING
    assert decision.candidates == ()


def _flat_universe(count, days):
    return {code(i): make_bars(code(i), days, ["100"] * len(days)) for i in range(1, count + 1)}


@pytest.mark.parametrize(("anomaly_count", "reason"), [(1, None), (2, ReasonCode.DATA_ADJ_FACTOR_MISSING)])
def test_adj_factor_anomalies_over_one_percent_are_no_trade(anomaly_count, reason):
    days = make_business_days(3)
    bars = _flat_universe(100, days)
    for i in range(1, anomaly_count + 1):
        bars[code(i)][-1] = replace(bars[code(i)][-1], adj_factor=None)

    decision = decide(bars, PRODUCTION, days=days)

    assert decision.no_trade_reason is reason
    assert [anomaly.code for anomaly in decision.anomalies] == [code(i) for i in range(1, anomaly_count + 1)]
    assert all(anomaly.kind is AdjustmentAnomalyKind.ADJ_FACTOR_MISSING for anomaly in decision.anomalies)
    if reason is None:
        assert decision.breadth.denominator == 99


def test_research_mode_does_not_self_adjust_or_detect_anomalies():
    days = make_business_days(3)
    bars = _flat_universe(10, days)
    bars[code(1)][-1] = replace(bars[code(1)][-1], adj_factor=None)

    decision = decide(bars, RESEARCH, days=days)

    assert decision.no_trade_reason is None
    assert decision.anomalies == ()


@pytest.mark.parametrize("mode", BOTH)
def test_breadth_denominator_zero_is_no_trade(mode):
    days = make_business_days(3)
    bars = {code(i): make_bars(code(i), days, ["100", "100", None]) for i in range(1, 4)}

    decision = decide(bars, mode, days=days)

    assert decision.no_trade_reason is ReasonCode.BREADTH_DENOMINATOR_ZERO
    assert decision.universe_size == 3


def test_skipped_limit_checks_are_reported():
    bars = market()
    bars[CAND] = bars[CAND][-60:]

    assert decide(bars, PRODUCTION).skipped_limit_checks == len(bars)


# --- 優先順位 ---------------------------------------------------------------


@pytest.mark.parametrize("mode", BOTH)
def test_candidates_are_sorted_by_deepest_deviation_then_code(mode):
    bars = build_market(
        DAYS,
        {
            code(3): candidate_closes(len(DAYS), last="80"),
            code(2): candidate_closes(len(DAYS), last="85"),
            code(1): candidate_closes(len(DAYS), last="85"),
        },
    )

    decision = decide(bars, mode)

    assert candidate_codes(decision) == [code(3), code(1), code(2)]
    assert decision.params_version == "f2-v1"


@pytest.mark.parametrize(
    ("mode", "expected"),
    [(PRODUCTION, [code(2), code(1)]), (RESEARCH, [code(1), code(2)])],
)
def test_research_sort_ties_in_float32_but_production_sorts_exactly(mode, expected):
    # 乖離の差は約1e-10。float32 では同じ値になり、研究と同じくコード順になる。
    bars = build_market(
        DAYS,
        {
            code(1): candidate_closes(len(DAYS), last="85.00000001"),
            code(2): candidate_closes(len(DAYS), last="85"),
        },
    )

    assert candidate_codes(decide(bars, mode)) == expected


# --- パラメータ ---------------------------------------------------------------


def test_params_reject_unimplemented_priority_or_stop_loss():
    with pytest.raises(ValueError):
        replace(F2_PARAMS_V1, priority="code")
    with pytest.raises(ValueError):
        replace(F2_PARAMS_V1, stop_loss_ratio=D("-0.10"))
