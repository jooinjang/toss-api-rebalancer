import json
import re
from decimal import Decimal

import httpx
import pytest
import respx
from rich.console import Console

from toss_rebalancer.client import Throttle, TossClient
from toss_rebalancer.config import PortfolioConfig
from toss_rebalancer.engine import PlannedOrder, RebalancePlan, Side
from toss_rebalancer.executor import (
    SafetyGateError,
    execute_plan,
    make_client_order_id,
    order_body,
    run_safety_gates,
)
from toss_rebalancer.snapshot import PortfolioSnapshot, PositionView

from .conftest import BASE_URL, error_envelope, make_settings, no_sleep, result, token_body

FX = Decimal("1000")
console = Console(quiet=True)


def planned(symbol: str, side: Side, usd: str) -> PlannedOrder:
    amount = Decimal(usd)
    return PlannedOrder(
        symbol=symbol,
        side=side,
        amount_usd=amount,
        amount_krw=amount * FX,
        current_weight_pct=Decimal(0),
        target_weight_pct=Decimal(0),
    )


def make_plan(orders: list[PlannedOrder], *, cash_krw: str = "10000000") -> RebalancePlan:
    snapshot = PortfolioSnapshot(
        positions={},
        cash_by_currency={"KRW": Decimal(cash_krw)},
        cash_krw_total=Decimal(cash_krw),
        fx_krw_per_usd=FX,
        prices_usd={},
        total_value_krw=Decimal(cash_krw),
    )
    sells = [o for o in orders if o.side is Side.SELL]
    buys = [o for o in orders if o.side is Side.BUY]
    return RebalancePlan(
        orders=[*sells, *buys],
        skipped=[],
        snapshot=snapshot,
        total_sell_krw=sum((o.amount_krw for o in sells), Decimal(0)),
        total_buy_krw=sum((o.amount_krw for o in buys), Decimal(0)),
        projected_cash_krw=Decimal(cash_krw),
    )


def make_config(settings: dict | None = None) -> PortfolioConfig:
    return PortfolioConfig.model_validate({"targets": {"cash": 100}, "settings": settings or {}})


def mock_buying_power(mock: respx.MockRouter, krw: str, usd: str = "0") -> None:
    for currency, value in (("KRW", krw), ("USD", usd)):
        mock.get("/api/v1/buying-power", params={"currency": currency}).respond(
            200, json=result({"currency": currency, "cashBuyingPower": value})
        )


def make_client(http: httpx.AsyncClient) -> TossClient:
    return TossClient(
        make_settings(toss_account_seq="1"),
        http,
        throttle=Throttle(sleep=no_sleep),
        sleep=no_sleep,
    )


def test_client_order_id_charset_and_length():
    order = planned("BRK.B", Side.SELL, "10")
    coid = make_client_order_id(order, "20260610120000abcd")
    assert re.fullmatch(r"[A-Za-z0-9_-]{1,36}", coid)
    assert "." not in coid
    long = planned("VERYLONGSYM", Side.BUY, "10")
    assert len(make_client_order_id(long, "20260610120000abcd")) <= 36


def test_client_order_id_preserves_dotted_symbol_distinction():
    run_id = "20260610120000abcd"
    dotted = make_client_order_id(planned("BRK.B", Side.SELL, "10"), run_id)
    plain = make_client_order_id(planned("BRKB", Side.SELL, "10"), run_id)

    assert dotted != plain
    assert dotted == "rb-20260610120000abcd-S-BRK_B"


def test_order_body_shape():
    body = order_body(planned("NVDA", Side.BUY, "123.45"), "run1")
    assert body == {
        "symbol": "NVDA",
        "side": "BUY",
        "orderType": "MARKET",
        "timeInForce": "DAY",
        "orderAmount": "123.45",
        "clientOrderId": "rb-run1-B-NVDA",
        "confirmHighValueOrder": False,
    }


async def test_gate_empty_plan():
    with pytest.raises(SafetyGateError, match="no orders"):
        await run_safety_gates(None, make_plan([]), make_config())


async def test_gate_max_order_krw():
    plan = make_plan([planned("NVDA", Side.BUY, "100")])  # = 100,000 KRW
    with pytest.raises(SafetyGateError, match="max_order_krw"):
        await run_safety_gates(None, plan, make_config({"max_order_krw": 50000}))


async def test_gate_turnover():
    plan = make_plan([planned("NVDA", Side.BUY, "6000")], cash_krw="10000000")
    with pytest.raises(SafetyGateError, match="turnover"):
        await run_safety_gates(None, plan, make_config({"max_turnover_pct": 50}))


async def test_gate_market_closed_blocks_and_force_bypasses():
    plan = make_plan([planned("NVDA", Side.BUY, "10")])
    async with httpx.AsyncClient() as http:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as mock:
            mock.post("/oauth2/token").respond(200, json=token_body())
            mock.get("/api/v1/market-calendar/US").respond(
                200, json=result({"today": {"open": False}})
            )
            client = make_client(http)
            with pytest.raises(SafetyGateError, match="not open"):
                await run_safety_gates(client, plan, make_config())
            await run_safety_gates(client, plan, make_config(), force=True)


async def test_gate_checks_all_sellable_quantities_before_any_orders():
    plan = make_plan([planned("AAPL", Side.SELL, "100"), planned("MSFT", Side.SELL, "50")])
    plan.snapshot.positions["AAPL"] = PositionView(
        symbol="AAPL",
        quantity=Decimal("10"),
        currency="USD",
        value_native=Decimal("100"),
        value_krw=Decimal("100000"),
        tradeable=True,
    )
    plan.snapshot.positions["MSFT"] = PositionView(
        symbol="MSFT",
        quantity=Decimal("10"),
        currency="USD",
        value_native=Decimal("50"),
        value_krw=Decimal("50000"),
        tradeable=True,
    )

    async with httpx.AsyncClient() as http:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as mock:
            mock.post("/oauth2/token").respond(200, json=token_body())
            mock.get("/api/v1/market-calendar/US").respond(
                200, json=result({"today": {"open": True}})
            )
            mock.get("/api/v1/sellable-quantity", params={"symbol": "AAPL"}).respond(
                200, json=result({"symbol": "AAPL", "sellableQuantity": "10"})
            )
            mock.get("/api/v1/sellable-quantity", params={"symbol": "MSFT"}).respond(
                200, json=result({"symbol": "MSFT", "sellableQuantity": "1"})
            )
            orders_route = mock.post("/api/v1/orders").respond(
                200, json=result({"orderId": "should-not-submit"})
            )

            with pytest.raises(SafetyGateError, match="sellable quantity"):
                await run_safety_gates(make_client(http), plan, make_config())

            assert orders_route.call_count == 0


async def test_sell_failure_aborts_before_buys():
    plan = make_plan([planned("AAPL", Side.SELL, "100"), planned("NVDA", Side.BUY, "100")])
    async with httpx.AsyncClient() as http:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as mock:
            mock.post("/oauth2/token").respond(200, json=token_body())
            orders_route = mock.post("/api/v1/orders").respond(
                400, json=error_envelope("insufficient-quantity")
            )

            report = await execute_plan(make_client(http), plan, console=console, sleep=no_sleep)

            assert report.aborted_after_failure
            assert len(report.failed) == 1
            assert report.failed[0].order.symbol == "AAPL"
            assert orders_route.call_count == 1  # the buy was never sent


async def test_sells_polled_then_buys_submitted_with_cash_recheck():
    plan = make_plan([planned("AAPL", Side.SELL, "100"), planned("NVDA", Side.BUY, "100")])
    async with httpx.AsyncClient() as http:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as mock:
            mock.post("/oauth2/token").respond(200, json=token_body())
            orders_route = mock.post("/api/v1/orders")
            orders_route.side_effect = [
                httpx.Response(200, json=result({"orderId": "o-sell"})),
                httpx.Response(200, json=result({"orderId": "o-buy"})),
            ]
            mock.get("/api/v1/orders/o-sell").respond(
                200, json=result({"orderId": "o-sell", "status": "FILLED"})
            )
            mock_buying_power(mock, "200000")

            report = await execute_plan(
                make_client(http), plan, console=console, run_id="r1", sleep=no_sleep
            )

            assert not report.failed
            assert [s.result.order_id for s in report.submitted] == ["o-sell", "o-buy"]
            sell_body = json.loads(orders_route.calls[0].request.content)
            buy_body = json.loads(orders_route.calls[1].request.content)
            assert sell_body["side"] == "SELL"
            assert sell_body["clientOrderId"] == "rb-r1-S-AAPL"
            assert buy_body["side"] == "BUY"
            assert buy_body["orderAmount"] == "100"


async def test_unfilled_sell_skips_buys():
    plan = make_plan([planned("AAPL", Side.SELL, "100"), planned("NVDA", Side.BUY, "100")])
    async with httpx.AsyncClient() as http:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as mock:
            mock.post("/oauth2/token").respond(200, json=token_body())
            orders_route = mock.post("/api/v1/orders").respond(
                200, json=result({"orderId": "o-sell"})
            )
            mock.get("/api/v1/orders/o-sell").respond(
                200, json=result({"orderId": "o-sell", "status": "SUBMITTED"})
            )

            report = await execute_plan(make_client(http), plan, console=console, sleep=no_sleep)

            assert report.skipped_buys_reason is not None
            assert "not fully filled" in report.skipped_buys_reason
            assert orders_route.call_count == 1


async def test_insufficient_live_cash_skips_buys():
    plan = make_plan([planned("NVDA", Side.BUY, "100")])
    async with httpx.AsyncClient() as http:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as mock:
            mock.post("/oauth2/token").respond(200, json=token_body())
            orders_route = mock.post("/api/v1/orders")
            mock_buying_power(mock, "50000")

            report = await execute_plan(make_client(http), plan, console=console, sleep=no_sleep)

            assert report.skipped_buys_reason is not None
            assert "buying power" in report.skipped_buys_reason
            assert orders_route.call_count == 0


async def test_high_value_confirm_resends_once(monkeypatch):
    plan = make_plan([planned("NVDA", Side.BUY, "100")])
    monkeypatch.setattr("typer.confirm", lambda *a, **k: True)
    async with httpx.AsyncClient() as http:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as mock:
            mock.post("/oauth2/token").respond(200, json=token_body())
            mock_buying_power(mock, "200000")
            orders_route = mock.post("/api/v1/orders")
            orders_route.side_effect = [
                httpx.Response(400, json=error_envelope("confirm-high-value-required")),
                httpx.Response(200, json=result({"orderId": "o-1"})),
            ]

            report = await execute_plan(make_client(http), plan, console=console, sleep=no_sleep)

            assert not report.failed
            second = json.loads(orders_route.calls[1].request.content)
            assert second["confirmHighValueOrder"] is True


async def test_buy_failure_recorded_but_other_buys_continue():
    plan = make_plan([planned("NVDA", Side.BUY, "100"), planned("TSLA", Side.BUY, "50")])
    async with httpx.AsyncClient() as http:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as mock:
            mock.post("/oauth2/token").respond(200, json=token_body())
            mock_buying_power(mock, "500000")
            orders_route = mock.post("/api/v1/orders")
            orders_route.side_effect = [
                httpx.Response(400, json=error_envelope("some-error")),
                httpx.Response(200, json=result({"orderId": "o-2"})),
            ]

            report = await execute_plan(make_client(http), plan, console=console, sleep=no_sleep)

            assert len(report.failed) == 1
            assert report.failed[0].order.symbol == "NVDA"
            assert len(report.submitted) == 1
            assert report.submitted[0].order.symbol == "TSLA"
            assert not report.aborted_after_failure
