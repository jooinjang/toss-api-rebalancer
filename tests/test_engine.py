from decimal import Decimal

import pytest

from toss_rebalancer.config import PortfolioConfig
from toss_rebalancer.engine import PlanError, Side, compute_plan
from toss_rebalancer.snapshot import PortfolioSnapshot, PositionView

FX = Decimal("1000")  # round number keeps expected values easy to read


def make_config(targets: dict, settings: dict | None = None) -> PortfolioConfig:
    raw: dict = {"targets": targets}
    if settings is not None:
        raw["settings"] = settings
    return PortfolioConfig.model_validate(raw)


def usd_position(symbol: str, value_usd: str, *, tradeable: bool = True, currency: str = "USD") -> PositionView:
    value = Decimal(value_usd)
    return PositionView(
        symbol=symbol,
        quantity=Decimal(1),
        currency=currency,
        value_native=value,
        value_krw=value * FX if currency == "USD" else value,
        tradeable=tradeable,
    )


def make_snapshot(
    positions: list[PositionView] | None = None,
    *,
    cash_krw: str = "0",
    cash_usd: str = "0",
) -> PortfolioSnapshot:
    positions = positions or []
    cash_by_currency = {"KRW": Decimal(cash_krw), "USD": Decimal(cash_usd)}
    cash_krw_total = Decimal(cash_krw) + Decimal(cash_usd) * FX
    return PortfolioSnapshot(
        positions={p.symbol: p for p in positions},
        cash_by_currency=cash_by_currency,
        cash_krw_total=cash_krw_total,
        fx_krw_per_usd=FX,
        prices_usd={},
        total_value_krw=cash_krw_total + sum((p.value_krw for p in positions), Decimal(0)),
    )


def test_all_cash_buys_every_target():
    snap = make_snapshot(cash_krw="1000000")
    plan = compute_plan(snap, make_config({"cash": 40, "NVDA": 40, "TSLA": 20}))

    assert [(o.symbol, o.side) for o in plan.orders] == [("NVDA", Side.BUY), ("TSLA", Side.BUY)]
    nvda, tsla = plan.orders
    assert nvda.amount_krw == Decimal("400000")
    assert nvda.amount_usd == Decimal("400.00")
    assert tsla.amount_usd == Decimal("200.00")
    assert plan.projected_cash_krw == Decimal("400000")


def test_held_symbol_missing_from_targets_is_fully_sold():
    snap = make_snapshot([usd_position("AAPL", "100")], cash_krw="900000")
    plan = compute_plan(snap, make_config({"cash": 100}))

    assert len(plan.orders) == 1
    order = plan.orders[0]
    assert (order.symbol, order.side) == ("AAPL", Side.SELL)
    assert order.amount_usd == Decimal("100.00")
    assert order.target_weight_pct == 0


def test_sells_come_before_buys_and_are_sorted_desc():
    snap = make_snapshot(
        [usd_position("AAPL", "300"), usd_position("MSFT", "100")],
        cash_krw="600000",
    )
    plan = compute_plan(
        snap, make_config({"cash": 0, "NVDA": 60, "TSLA": 30, "AAPL": 5, "MSFT": 5})
    )
    sides = [o.side for o in plan.orders]
    assert sides == sorted(sides, key=lambda s: s is Side.BUY)  # sells first
    sells = [o for o in plan.orders if o.side is Side.SELL]
    buys = [o for o in plan.orders if o.side is Side.BUY]
    assert [o.symbol for o in sells] == ["AAPL", "MSFT"]
    assert sells[0].amount_krw >= sells[1].amount_krw
    assert buys[0].amount_krw >= buys[1].amount_krw


def test_dust_below_min_order_skipped():
    snap = make_snapshot(cash_krw="1000000")
    plan = compute_plan(
        snap,
        make_config({"cash": 99.5, "NVDA": 0.5}, {"min_order_krw": 10000, "band_pct": 0}),
    )
    assert plan.orders == []
    assert plan.skipped[0].symbol == "NVDA"
    assert "min_order_krw" in plan.skipped[0].reason


def test_drift_inside_band_skipped():
    # NVDA held at 50.4% vs target 50% -> 0.4%p drift, inside the 0.5 band.
    snap = make_snapshot([usd_position("NVDA", "504")], cash_krw="496000")
    plan = compute_plan(
        snap, make_config({"cash": 50, "NVDA": 50}, {"min_order_krw": 0, "band_pct": 0.5})
    )
    assert plan.orders == []
    assert "band" in plan.skipped[0].reason


def test_amount_rounded_down_to_cents():
    snap = make_snapshot(cash_krw="1000")
    plan = compute_plan(
        snap, make_config({"cash": 0, "NVDA": 100}, {"min_order_krw": 0, "band_pct": 0})
    )
    # 1000 KRW / 1000 fx = $1; with weight games we want a repeating decimal:
    snap2 = make_snapshot(cash_krw="1000000")
    plan2 = compute_plan(
        snap2, make_config({"cash": 100 - Decimal("33.333"), "NVDA": Decimal("33.333")},
                           {"min_order_krw": 0, "band_pct": 0})
    )
    assert plan.orders[0].amount_usd == Decimal("1.00")
    assert plan2.orders[0].amount_usd == Decimal("333.33")  # 333.330 KRW->USD floor


def test_sell_clamped_to_position_value():
    # Target 0 with min_order tiny; delta can never exceed value, but clamp
    # also protects mixed cases where target < current.
    snap = make_snapshot([usd_position("AAPL", "50")], cash_krw="950000")
    plan = compute_plan(snap, make_config({"cash": 100}, {"min_order_krw": 0, "band_pct": 0}))
    assert plan.orders[0].amount_usd == Decimal("50.00")


def test_untradeable_position_counts_toward_total_but_never_traded():
    kr = PositionView(
        symbol="005930",
        quantity=Decimal(10),
        currency="KRW",
        value_native=Decimal("500000"),
        value_krw=Decimal("500000"),
        tradeable=False,
    )
    snap = make_snapshot([kr], cash_krw="500000")
    plan = compute_plan(snap, make_config({"cash": 50, "NVDA": 50}))
    # NVDA target = 50% of 1,000,000 = 500,000 — funded entirely from cash.
    assert [o.symbol for o in plan.orders] == ["NVDA"]
    assert plan.orders[0].amount_krw == Decimal("500000")
    assert all(o.symbol != "005930" for o in plan.orders)


def test_infeasible_buys_raise():
    # Large untradeable KR position inflates the total; buys cannot be funded.
    kr = PositionView(
        symbol="005930",
        quantity=Decimal(10),
        currency="KRW",
        value_native=Decimal("900000"),
        value_krw=Decimal("900000"),
        tradeable=False,
    )
    snap = make_snapshot([kr], cash_krw="100000")
    with pytest.raises(PlanError, match="exceed available"):
        compute_plan(snap, make_config({"cash": 0, "NVDA": 100}))


def test_zero_total_raises():
    snap = make_snapshot(cash_krw="0")
    with pytest.raises(PlanError, match="positive"):
        compute_plan(snap, make_config({"cash": 100}))


def test_balanced_portfolio_produces_no_orders():
    snap = make_snapshot([usd_position("NVDA", "500")], cash_krw="500000")
    plan = compute_plan(snap, make_config({"cash": 50, "NVDA": 50}))
    assert plan.orders == []
    assert plan.skipped == []
    assert plan.projected_cash_krw == Decimal("500000")


def test_projected_cash_and_totals():
    snap = make_snapshot([usd_position("AAPL", "200")], cash_krw="800000")
    plan = compute_plan(
        snap, make_config({"cash": 50, "NVDA": 50}, {"min_order_krw": 0, "band_pct": 0})
    )
    assert plan.total_sell_krw == Decimal("200000")
    assert plan.total_buy_krw == Decimal("500000")
    assert plan.projected_cash_krw == Decimal("500000")
