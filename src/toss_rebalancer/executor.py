"""Order execution: safety gates, sell leg, cash recheck, buy leg.

Sequence (fail-closed at every step):
1. Safety gates — US market open, per-order cap, turnover cap.
2. Submit every SELL (market order, orderAmount). Any sell failure aborts the
   run before buys: buys depend on sell proceeds.
3. Poll sells to terminal status (bounded), then re-fetch buying power and
   verify the buy leg still fits live cash. If not, stop and tell the user to
   re-run — the plan is recomputed from live state, so a re-run converges.
4. Submit BUYs; individual failures are reported, nothing is rolled back.
"""

import asyncio
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal

from rich.console import Console

from toss_rebalancer import api
from toss_rebalancer.client import HighValueConfirmRequired, TossClient, TossError
from toss_rebalancer.config import PortfolioConfig
from toss_rebalancer.engine import PlannedOrder, RebalancePlan, Side
from toss_rebalancer.models import OrderResult

POLL_INTERVAL_SECONDS = 2.0
POLL_TIMEOUT_SECONDS = 30.0


class SafetyGateError(Exception):
    """A pre-trade safety check failed; nothing was submitted."""


@dataclass(frozen=True)
class SubmittedOrder:
    order: PlannedOrder
    result: OrderResult
    status: str | None = None


@dataclass(frozen=True)
class FailedOrder:
    order: PlannedOrder
    error: TossError


@dataclass
class ExecutionReport:
    submitted: list[SubmittedOrder] = field(default_factory=list)
    failed: list[FailedOrder] = field(default_factory=list)
    aborted_after_failure: bool = False
    skipped_buys_reason: str | None = None


def make_run_id(now: datetime | None = None) -> str:
    now = now or datetime.now(UTC)
    return f"{now:%Y%m%d%H%M%S}{secrets.token_hex(2)}"


def make_client_order_id(order: PlannedOrder, run_id: str) -> str:
    """Stable within a run (safe to resend on a transient retry), unique
    across runs. Must match ^[A-Za-z0-9_-]{1,36}$."""
    symbol = order.symbol.replace(".", "_")
    raw = f"rb-{run_id}-{order.side[0]}-{symbol}"
    return "".join(c for c in raw if c.isalnum() or c in "_-")[:36]


def order_body(order: PlannedOrder, run_id: str, *, confirm_high_value: bool = False) -> dict:
    return {
        "symbol": order.symbol,
        "side": str(order.side),
        "orderType": "MARKET",
        "timeInForce": "DAY",
        "orderAmount": format(order.amount_usd, "f"),
        "clientOrderId": make_client_order_id(order, run_id),
        "confirmHighValueOrder": confirm_high_value,
    }


async def run_safety_gates(
    client: TossClient,
    plan: RebalancePlan,
    config: PortfolioConfig,
    *,
    force: bool = False,
) -> None:
    if not plan.orders:
        raise SafetyGateError("plan has no orders")

    settings = config.settings
    if settings.max_order_krw is not None:
        for order in plan.orders:
            if order.amount_krw > settings.max_order_krw:
                raise SafetyGateError(
                    f"{order.side} {order.symbol} ₩{order.amount_krw:,.0f} exceeds "
                    f"max_order_krw ₩{settings.max_order_krw:,.0f}"
                )
    if settings.max_turnover_pct is not None:
        turnover_pct = plan.turnover_krw / plan.snapshot.total_value_krw * 100
        if turnover_pct > settings.max_turnover_pct:
            raise SafetyGateError(
                f"turnover {turnover_pct:.1f}% exceeds max_turnover_pct "
                f"{settings.max_turnover_pct}%"
            )

    for order in (o for o in plan.orders if o.side is Side.SELL):
        position = plan.snapshot.positions.get(order.symbol)
        if (
            position is None
            or position.quantity <= 0
            or position.value_native <= 0
        ):
            raise SafetyGateError(
                f"cannot verify sellable quantity for {order.symbol}; "
                "position data is missing or invalid"
            )
        sellable = await api.get_sellable_quantity(client, order.symbol)
        if sellable.sellable_quantity is None:
            raise SafetyGateError(
                f"cannot verify sellable quantity for {order.symbol}; "
                "endpoint returned no sellableQuantity"
            )
        required_quantity = order.amount_usd / (position.value_native / position.quantity)
        if sellable.sellable_quantity < required_quantity:
            raise SafetyGateError(
                f"sellable quantity for {order.symbol} is {sellable.sellable_quantity}, "
                f"below required {required_quantity}"
            )

    if not force:
        if not await api.is_us_market_open_today(client):
            raise SafetyGateError(
                "US market is not open today (or the calendar is unavailable); "
                "use --force to override"
            )


async def _submit(
    client: TossClient,
    order: PlannedOrder,
    run_id: str,
    console: Console,
) -> OrderResult:
    """Submit one order, handling the high-value confirmation round-trip."""
    try:
        return await api.place_order(client, order_body(order, run_id))
    except HighValueConfirmRequired:
        console.print(
            f"[yellow]{order.side} {order.symbol} ${order.amount_usd:,.2f} is flagged "
            f"as a high-value order.[/yellow]"
        )
        if not _confirm_high_value(order):
            raise
        return await api.place_order(
            client, order_body(order, run_id, confirm_high_value=True)
        )


def _confirm_high_value(order: PlannedOrder) -> bool:
    import typer

    return typer.confirm(
        f"Re-send {order.side} {order.symbol} ${order.amount_usd:,.2f} with "
        "confirmHighValueOrder=true?",
        default=False,
    )


async def _wait_terminal(
    client: TossClient,
    submitted: list[SubmittedOrder],
    *,
    sleep=asyncio.sleep,
) -> list[SubmittedOrder]:
    """Poll orders until every one is terminal or the timeout elapses."""
    deadline = POLL_TIMEOUT_SECONDS
    elapsed = 0.0
    statuses: dict[str, str | None] = {s.result.order_id: s.status for s in submitted}
    pending = {s.result.order_id for s in submitted}
    while pending and elapsed < deadline:
        for order_id in list(pending):
            info = await api.get_order(client, order_id)
            statuses[order_id] = info.status
            if info.is_terminal:
                pending.discard(order_id)
        if pending:
            await sleep(POLL_INTERVAL_SECONDS)
            elapsed += POLL_INTERVAL_SECONDS
    return [
        SubmittedOrder(s.order, s.result, statuses.get(s.result.order_id))
        for s in submitted
    ]


async def execute_plan(
    client: TossClient,
    plan: RebalancePlan,
    *,
    console: Console,
    run_id: str | None = None,
    sleep=asyncio.sleep,
) -> ExecutionReport:
    run_id = run_id or make_run_id()
    report = ExecutionReport()
    sells = [o for o in plan.orders if o.side is Side.SELL]
    buys = [o for o in plan.orders if o.side is Side.BUY]

    for order in sells:
        try:
            result = await _submit(client, order, run_id, console)
        except TossError as exc:
            report.failed.append(FailedOrder(order, exc))
            report.aborted_after_failure = True
            return report
        report.submitted.append(SubmittedOrder(order, result))
        console.print(f"SELL {order.symbol} ${order.amount_usd:,.2f} → {result.order_id}")

    if sells and buys:
        report.submitted = await _wait_terminal(client, report.submitted, sleep=sleep)
        unfilled = [s for s in report.submitted if s.status != "FILLED"]
        if unfilled:
            names = ", ".join(f"{s.order.symbol}={s.status}" for s in unfilled)
            report.skipped_buys_reason = (
                f"sell leg not fully filled within {POLL_TIMEOUT_SECONDS:.0f}s "
                f"({names}); re-run `rebalance` once sells settle"
            )
            return report

    if buys:
        # Re-check live cash before spending sell proceeds: fills/fees may
        # differ from the snapshot the plan was computed from.
        buying_powers = await api.get_buying_powers(client)
        fx = plan.snapshot.fx_krw_per_usd
        available_krw = Decimal(0)
        for bp in buying_powers:
            if bp.currency == "KRW" and bp.cash_buying_power is not None:
                available_krw += bp.cash_buying_power
            elif bp.currency == "USD" and bp.cash_buying_power is not None:
                available_krw += bp.cash_buying_power * fx
        total_buy_krw = sum((o.amount_krw for o in buys), Decimal(0))
        if total_buy_krw > available_krw:
            report.skipped_buys_reason = (
                f"live buying power ₩{available_krw:,.0f} is short of planned buys "
                f"₩{total_buy_krw:,.0f}; re-run `rebalance` to recompute from live state"
            )
            return report

    for order in buys:
        try:
            result = await _submit(client, order, run_id, console)
        except TossError as exc:
            report.failed.append(FailedOrder(order, exc))
            continue
        report.submitted.append(SubmittedOrder(order, result))
        console.print(f"BUY {order.symbol} ${order.amount_usd:,.2f} → {result.order_id}")

    return report
