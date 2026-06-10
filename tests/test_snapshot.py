from decimal import Decimal

import httpx
import pytest
import respx

from toss_rebalancer.client import Throttle, TossClient
from toss_rebalancer.config import PortfolioConfig
from toss_rebalancer.snapshot import SnapshotError, build_snapshot

from .conftest import BASE_URL, holding_json, make_settings, no_sleep, result, token_body

FX = "1400"


def make_config(targets: dict) -> PortfolioConfig:
    return PortfolioConfig.model_validate({"targets": targets})


def mock_api(
    mock: respx.MockRouter,
    *,
    holdings: list | None = None,
    buying_power: dict | None = None,
    prices: list | None = None,
    fx_rate: str | None = FX,
) -> None:
    mock.post("/oauth2/token").respond(200, json=token_body())
    mock.get("/api/v1/accounts").respond(200, json=result([{"accountSeq": 1}]))
    mock.get("/api/v1/holdings").respond(200, json=result({"items": holdings or []}))
    # buying-power requires ?currency= and returns one entry per call.
    if buying_power is None:
        buying_power = {"KRW": "1000000", "USD": "0"}
    for currency, value in buying_power.items():
        body = value if isinstance(value, dict) else {
            "currency": currency, "cashBuyingPower": value
        }
        mock.get("/api/v1/buying-power", params={"currency": currency}).respond(
            200, json=result(body)
        )
    mock.get("/api/v1/prices").respond(200, json=result(prices or []))
    fx_body = {"baseCurrency": "USD", "quoteCurrency": "KRW"}
    if fx_rate is not None:
        fx_body["rate"] = fx_rate
    mock.get("/api/v1/exchange-rate").respond(200, json=result(fx_body))


async def snapshot_with(mock_kwargs: dict, targets: dict):
    async with httpx.AsyncClient() as http:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as mock:
            mock_api(mock, **mock_kwargs)
            client = TossClient(
                make_settings(), http, throttle=Throttle(sleep=no_sleep), sleep=no_sleep
            )
            return await build_snapshot(client, make_config(targets))


async def test_krw_usd_cash_merged_via_fx():
    snap = await snapshot_with(
        {
            "buying_power": {"KRW": "1400000", "USD": "100"},
            "holdings": [holding_json("NVDA", amount="50")],
            "prices": [{"symbol": "NVDA", "lastPrice": "50", "currency": "USD"}],
        },
        {"cash": 50, "NVDA": 50},
    )
    assert snap.cash_krw_total == Decimal("1540000")  # 1.4M + 100*1400
    assert snap.positions["NVDA"].value_krw == Decimal("70000")
    assert snap.total_value_krw == Decimal("1610000")


async def test_both_currencies_fetched():
    snap = await snapshot_with(
        {"buying_power": {"KRW": "500", "USD": "0"}},
        {"cash": 100},
    )
    assert snap.cash_by_currency == {"KRW": Decimal("500"), "USD": Decimal("0")}


async def test_market_value_fallback_to_last_price_times_quantity():
    snap = await snapshot_with(
        {
            "holdings": [holding_json("NVDA", quantity="2", amount=None, last_price="30")],
            "prices": [{"symbol": "NVDA", "lastPrice": "30", "currency": "USD"}],
        },
        {"cash": 50, "NVDA": 50},
    )
    assert snap.positions["NVDA"].value_native == Decimal("60")


async def test_holding_without_value_fails_closed():
    with pytest.raises(SnapshotError, match="no market value"):
        await snapshot_with(
            {
                "holdings": [holding_json("NVDA", amount=None)],
                "prices": [{"symbol": "NVDA", "lastPrice": "30", "currency": "USD"}],
            },
            {"cash": 50, "NVDA": 50},
        )


async def test_missing_target_price_fails_closed():
    with pytest.raises(SnapshotError, match="no price returned.*TSLA"):
        await snapshot_with(
            {"prices": [{"symbol": "NVDA", "lastPrice": "30", "currency": "USD"}]},
            {"cash": 50, "NVDA": 25, "TSLA": 25},
        )


async def test_missing_fx_fails_closed():
    with pytest.raises(Exception, match="rate"):
        await snapshot_with({"fx_rate": None}, {"cash": 100})


async def test_unsupported_currency_fails_closed():
    with pytest.raises(SnapshotError, match="unsupported currency"):
        await snapshot_with(
            {
                "holdings": [holding_json("7203", currency="JPY")],
            },
            {"cash": 100},
        )


async def test_non_usd_target_quote_fails_closed():
    with pytest.raises(SnapshotError, match="expected USD"):
        await snapshot_with(
            {"prices": [{"symbol": "NVDA", "lastPrice": "30", "currency": "KRW"}]},
            {"cash": 50, "NVDA": 50},
        )


async def test_kr_holding_valued_but_not_tradeable():
    snap = await snapshot_with(
        {
            "holdings": [holding_json("005930", currency="KRW", amount="70000")],
        },
        {"cash": 100},
    )
    pos = snap.positions["005930"]
    assert pos.tradeable is False
    assert pos.value_krw == Decimal("70000")


async def test_zero_quantity_holdings_ignored():
    snap = await snapshot_with(
        {
            "holdings": [holding_json("NVDA", quantity="0", amount="0")],
            "prices": [{"symbol": "NVDA", "lastPrice": "30", "currency": "USD"}],
        },
        {"cash": 50, "NVDA": 50},
    )
    assert snap.positions == {}


async def test_incomplete_buying_power_fails_closed():
    with pytest.raises(SnapshotError, match="incomplete"):
        await snapshot_with(
            {"buying_power": {"KRW": {"currency": "KRW"}, "USD": "0"}},
            {"cash": 100},
        )
