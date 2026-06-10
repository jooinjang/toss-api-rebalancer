"""Pure rebalancing math: snapshot + targets -> ordered trade plan.

No I/O. All amounts Decimal. Conservative rounding: order amounts are rounded
DOWN to whole cents so we never trade more than the computed delta.
"""

from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal
from enum import StrEnum

from toss_rebalancer.config import PortfolioConfig
from toss_rebalancer.snapshot import PortfolioSnapshot

_CENTS = Decimal("0.01")
_HUNDRED = Decimal(100)


class PlanError(Exception):
    """The plan cannot be computed or is infeasible."""


class Side(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


@dataclass(frozen=True)
class PlannedOrder:
    symbol: str
    side: Side
    amount_usd: Decimal
    amount_krw: Decimal
    current_weight_pct: Decimal
    target_weight_pct: Decimal


@dataclass(frozen=True)
class SkippedTrade:
    symbol: str
    delta_krw: Decimal
    reason: str


@dataclass(frozen=True)
class RebalancePlan:
    orders: list[PlannedOrder]  # all sells first, then buys; each by size desc
    skipped: list[SkippedTrade]
    snapshot: PortfolioSnapshot
    total_sell_krw: Decimal
    total_buy_krw: Decimal
    projected_cash_krw: Decimal

    @property
    def turnover_krw(self) -> Decimal:
        return self.total_sell_krw + self.total_buy_krw


def weight_pct(value_krw: Decimal, total_krw: Decimal) -> Decimal:
    return value_krw / total_krw * _HUNDRED


def compute_plan(snapshot: PortfolioSnapshot, config: PortfolioConfig) -> RebalancePlan:
    total = snapshot.total_value_krw
    if total <= 0:
        raise PlanError(f"total portfolio value must be positive, got {total}")
    fx = snapshot.fx_krw_per_usd
    settings = config.settings

    # Universe: every configured stock target plus every held tradeable
    # position not in the config (implicit target 0 -> full exit).
    targets = dict(config.stock_targets)
    for symbol, position in snapshot.positions.items():
        if position.tradeable and symbol not in targets:
            targets[symbol] = Decimal(0)

    sells: list[PlannedOrder] = []
    buys: list[PlannedOrder] = []
    skipped: list[SkippedTrade] = []
    for symbol in sorted(targets):
        target_weight = targets[symbol]
        position = snapshot.positions.get(symbol)
        current_krw = position.value_krw if position is not None else Decimal(0)
        target_krw = total * target_weight / _HUNDRED
        delta_krw = target_krw - current_krw
        drift_pct = abs(weight_pct(delta_krw, total))

        if abs(delta_krw) < settings.min_order_krw:
            if delta_krw != 0:
                skipped.append(
                    SkippedTrade(symbol, delta_krw, f"below min_order_krw {settings.min_order_krw}")
                )
            continue
        if drift_pct < settings.band_pct:
            skipped.append(
                SkippedTrade(symbol, delta_krw, f"drift {drift_pct:.2f}%p inside band {settings.band_pct}%p")
            )
            continue

        amount_krw = abs(delta_krw)
        if delta_krw < 0:
            # Never sell more than the position is worth.
            amount_krw = min(amount_krw, current_krw)
        amount_usd = (amount_krw / fx).quantize(_CENTS, rounding=ROUND_DOWN)
        if amount_usd <= 0:
            skipped.append(SkippedTrade(symbol, delta_krw, "rounds to $0.00"))
            continue

        order = PlannedOrder(
            symbol=symbol,
            side=Side.SELL if delta_krw < 0 else Side.BUY,
            amount_usd=amount_usd,
            amount_krw=amount_krw,
            current_weight_pct=weight_pct(current_krw, total),
            target_weight_pct=target_weight,
        )
        (sells if order.side is Side.SELL else buys).append(order)

    sells.sort(key=lambda o: o.amount_krw, reverse=True)
    buys.sort(key=lambda o: o.amount_krw, reverse=True)
    total_sell_krw = sum((o.amount_krw for o in sells), Decimal(0))
    total_buy_krw = sum((o.amount_krw for o in buys), Decimal(0))

    # Feasibility: buys must fit in current cash plus sell proceeds. By
    # construction (weights sum to 100) this holds unless something the plan
    # cannot sell — an untradeable position, bad data — inflates the targets.
    # Fees/slippage at fill time are handled by the executor, which re-checks
    # live buying power after the sell leg before submitting any buy.
    available = snapshot.cash_krw_total + total_sell_krw
    if total_buy_krw > available:
        raise PlanError(
            f"planned buys ₩{total_buy_krw:,.0f} exceed available cash+proceeds "
            f"₩{available:,.0f}"
        )

    return RebalancePlan(
        orders=[*sells, *buys],
        skipped=skipped,
        snapshot=snapshot,
        total_sell_krw=total_sell_krw,
        total_buy_krw=total_buy_krw,
        projected_cash_krw=snapshot.cash_krw_total + total_sell_krw - total_buy_krw,
    )
