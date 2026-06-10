"""Assemble a fail-closed snapshot of the account: positions, cash, prices, FX.

Every value the rebalance math needs must be positively known. If anything is
missing — a holding without a market value, a target symbol without a price,
USD exposure without an FX rate — we abort with a specific error instead of
guessing.
"""

from dataclasses import dataclass
from decimal import Decimal

from toss_rebalancer import api
from toss_rebalancer.client import TossClient
from toss_rebalancer.config import PortfolioConfig
from toss_rebalancer.models import Holding

SUPPORTED_CURRENCIES = ("KRW", "USD")


class SnapshotError(Exception):
    """Required account/market data is missing or inconsistent."""


@dataclass(frozen=True)
class PositionView:
    symbol: str
    quantity: Decimal
    currency: str
    value_native: Decimal
    value_krw: Decimal
    tradeable: bool  # False for non-USD positions (KR etc.): valued, never traded


@dataclass(frozen=True)
class PortfolioSnapshot:
    positions: dict[str, PositionView]
    cash_by_currency: dict[str, Decimal]
    cash_krw_total: Decimal
    fx_krw_per_usd: Decimal
    prices_usd: dict[str, Decimal]  # last price per target symbol, in USD
    total_value_krw: Decimal


def _position_value_native(holding: Holding) -> Decimal | None:
    """Valuation priority: broker marketValue.amount, then lastPrice×quantity."""
    if holding.market_value is not None and holding.market_value.amount is not None:
        return holding.market_value.amount
    if holding.last_price is not None and holding.quantity is not None:
        return holding.last_price * holding.quantity
    return None


def _to_krw(amount: Decimal, currency: str, fx_krw_per_usd: Decimal) -> Decimal:
    if currency == "KRW":
        return amount
    if currency == "USD":
        return amount * fx_krw_per_usd
    raise SnapshotError(f"unsupported currency {currency!r}")


async def build_snapshot(client: TossClient, config: PortfolioConfig) -> PortfolioSnapshot:
    holdings = await api.get_holdings(client)
    buying_powers = await api.get_buying_powers(client)
    fx = await api.get_usd_krw_rate(client)
    if fx <= 0:
        raise SnapshotError(f"non-positive USD/KRW rate: {fx}")

    # Prices for every configured target symbol, held or not.
    target_symbols = sorted(config.stock_targets)
    prices_usd: dict[str, Decimal] = {}
    if target_symbols:
        for price in await api.get_prices(client, target_symbols):
            if price.last_price is None:
                continue
            if price.currency is not None and price.currency != "USD":
                raise SnapshotError(
                    f"target {price.symbol} quotes in {price.currency}, expected USD"
                )
            prices_usd[price.symbol] = price.last_price
        missing = [s for s in target_symbols if s not in prices_usd]
        if missing:
            raise SnapshotError(f"no price returned for target symbol(s): {', '.join(missing)}")

    positions: dict[str, PositionView] = {}
    for holding in holdings:
        quantity = holding.quantity or Decimal(0)
        if quantity == 0:
            continue
        currency = holding.currency
        if currency is None:
            raise SnapshotError(f"holding {holding.symbol} has no currency")
        if currency not in SUPPORTED_CURRENCIES:
            raise SnapshotError(
                f"holding {holding.symbol} is in unsupported currency {currency!r}"
            )
        value_native = _position_value_native(holding)
        if value_native is None:
            raise SnapshotError(
                f"holding {holding.symbol} has quantity {quantity} but no market value"
            )
        positions[holding.symbol] = PositionView(
            symbol=holding.symbol,
            quantity=quantity,
            currency=currency,
            value_native=value_native,
            value_krw=_to_krw(value_native, currency, fx),
            tradeable=currency == "USD",
        )

    cash_by_currency: dict[str, Decimal] = {}
    for bp in buying_powers:
        if bp.currency is None or bp.cash_buying_power is None:
            raise SnapshotError(f"buying-power entry is incomplete: {bp!r}")
        if bp.currency not in SUPPORTED_CURRENCIES:
            raise SnapshotError(f"buying-power in unsupported currency {bp.currency!r}")
        if bp.currency in cash_by_currency:
            raise SnapshotError(f"duplicate buying-power entry for {bp.currency}")
        cash_by_currency[bp.currency] = bp.cash_buying_power
    if not cash_by_currency:
        raise SnapshotError("buying-power returned no usable cash entries")

    cash_krw_total = sum(
        (_to_krw(amount, currency, fx) for currency, amount in cash_by_currency.items()),
        Decimal(0),
    )
    total_value_krw = cash_krw_total + sum(
        (p.value_krw for p in positions.values()), Decimal(0)
    )
    return PortfolioSnapshot(
        positions=positions,
        cash_by_currency=cash_by_currency,
        cash_krw_total=cash_krw_total,
        fx_krw_per_usd=fx,
        prices_usd=prices_usd,
        total_value_krw=total_value_krw,
    )
