"""Thin typed wrappers over the Toss OpenAPI endpoints this tool uses."""

from decimal import Decimal
from typing import Any

from toss_rebalancer.client import TossClient, TossError
from toss_rebalancer.models import (
    Account,
    BuyingPower,
    Holding,
    MarketCalendar,
    OrderResult,
    OrderStatusInfo,
    Price,
    SellableQuantity,
)

#: GET /api/v1/prices accepts at most this many symbols per request.
MAX_PRICE_SYMBOLS = 200


async def get_accounts(client: TossClient) -> list[Account]:
    body = await client.get("/api/v1/accounts", group="account")
    return [Account.model_validate(item) for item in body or []]


async def get_holdings(client: TossClient) -> list[Holding]:
    """The holdings body wraps the position list in "items" next to totals."""
    body = await client.get("/api/v1/holdings", account=True, group="asset")
    items = body.get("items") if isinstance(body, dict) else body
    return [Holding.model_validate(item) for item in items or []]


async def get_buying_power(client: TossClient, currency: str) -> BuyingPower:
    """The endpoint requires a currency param and returns one entry per call."""
    body = await client.get(
        "/api/v1/buying-power",
        params={"currency": currency},
        account=True,
        group="asset",
    )
    return BuyingPower.model_validate(body or {})


async def get_buying_powers(client: TossClient) -> list[BuyingPower]:
    return [await get_buying_power(client, c) for c in ("KRW", "USD")]


async def get_prices(client: TossClient, symbols: list[str]) -> list[Price]:
    if not symbols:
        return []
    if len(symbols) > MAX_PRICE_SYMBOLS:
        raise TossError(
            message=f"/api/v1/prices accepts at most {MAX_PRICE_SYMBOLS} symbols, got {len(symbols)}"
        )
    body = await client.get(
        "/api/v1/prices", params={"symbols": ",".join(symbols)}, group="market"
    )
    return [Price.model_validate(item) for item in body or []]


async def get_usd_krw_rate(client: TossClient) -> Decimal:
    body = await client.get(
        "/api/v1/exchange-rate",
        params={"baseCurrency": "USD", "quoteCurrency": "KRW"},
        group="market",
    )
    rate = (body or {}).get("rate") if isinstance(body, dict) else None
    if rate is None:
        raise TossError(message="exchange-rate returned no USD/KRW rate")
    return Decimal(str(rate))


async def is_us_market_open_today(client: TossClient) -> bool:
    """True unless the calendar positively says today is closed (fail-open
    here would be wrong: unknown => treat as closed and require --force)."""
    body = await client.get("/api/v1/market-calendar/US", group="market")
    calendar = MarketCalendar.model_validate(body or {})
    if calendar.today is None or calendar.today.is_open is None:
        return False
    return calendar.today.is_open


async def get_sellable_quantity(client: TossClient, symbol: str) -> SellableQuantity:
    body = await client.get(
        "/api/v1/sellable-quantity",
        params={"symbol": symbol},
        account=True,
        group="asset",
    )
    return SellableQuantity.model_validate(body or {})


async def place_order(client: TossClient, body: dict[str, Any]) -> OrderResult:
    result = await client.post("/api/v1/orders", json=body, account=True, group="order")
    return OrderResult.model_validate(result)


async def get_order(client: TossClient, order_id: str) -> OrderStatusInfo:
    body = await client.get(f"/api/v1/orders/{order_id}", account=True, group="order")
    return OrderStatusInfo.model_validate(body)
