"""Rich rendering of the rebalance plan and execution report."""

from decimal import Decimal

from rich.console import Console
from rich.table import Table

from toss_rebalancer.config import PortfolioConfig
from toss_rebalancer.engine import RebalancePlan, Side, weight_pct


def _krw(value: Decimal) -> str:
    return f"₩{value:,.0f}"


def _usd(value: Decimal) -> str:
    return f"${value:,.2f}"


def _pct(value: Decimal) -> str:
    return f"{value:.2f}%"


def render_plan(console: Console, plan: RebalancePlan, config: PortfolioConfig) -> None:
    snapshot = plan.snapshot
    total = snapshot.total_value_krw

    table = Table(title="Rebalance Plan", show_lines=False)
    table.add_column("Symbol")
    table.add_column("Value", justify="right")
    table.add_column("Current %", justify="right")
    table.add_column("Target %", justify="right")
    table.add_column("Drift", justify="right")
    table.add_column("Action", justify="center")
    table.add_column("Amount $", justify="right")
    table.add_column("Amount ₩", justify="right")

    planned = {o.symbol: o for o in plan.orders}
    skipped = {s.symbol: s for s in plan.skipped}

    symbols = sorted(
        set(config.stock_targets) | set(snapshot.positions),
        key=lambda s: -(snapshot.positions[s].value_krw if s in snapshot.positions else Decimal(0)),
    )
    for symbol in symbols:
        position = snapshot.positions.get(symbol)
        current_krw = position.value_krw if position is not None else Decimal(0)
        current_pct = weight_pct(current_krw, total)
        target = config.stock_targets.get(symbol, Decimal(0))
        drift = current_pct - target

        if position is not None and not position.tradeable:
            table.add_row(
                f"[dim]{symbol}[/dim]",
                _krw(current_krw),
                _pct(current_pct),
                "—",
                "—",
                "[dim]held (KR, not traded)[/dim]",
                "—",
                "—",
            )
            continue

        order = planned.get(symbol)
        skip = skipped.get(symbol)
        if order is not None:
            color = "red" if order.side is Side.SELL else "green"
            action = f"[{color}]{order.side}[/{color}]"
            amount_usd, amount_krw = _usd(order.amount_usd), _krw(order.amount_krw)
        elif skip is not None:
            action = f"[dim]skip: {skip.reason}[/dim]"
            amount_usd = amount_krw = "—"
        else:
            action = "[dim]hold[/dim]"
            amount_usd = amount_krw = "—"
        table.add_row(
            symbol,
            _krw(current_krw),
            _pct(current_pct),
            _pct(target),
            f"{drift:+.2f}%p",
            action,
            amount_usd,
            amount_krw,
        )

    cash_pct_now = weight_pct(snapshot.cash_krw_total, total)
    projected_pct = weight_pct(plan.projected_cash_krw, total)
    table.add_section()
    table.add_row(
        "[bold]cash[/bold]",
        _krw(snapshot.cash_krw_total),
        _pct(cash_pct_now),
        _pct(config.cash_pct),
        f"{cash_pct_now - config.cash_pct:+.2f}%p",
        f"→ {_pct(projected_pct)} after trades",
        "—",
        _krw(plan.projected_cash_krw),
    )

    console.print(table)
    cash_detail = " + ".join(
        f"{cur} {amt:,.2f}" for cur, amt in sorted(snapshot.cash_by_currency.items())
    )
    console.print(
        f"Total {_krw(total)}  |  cash: {cash_detail}  |  "
        f"FX 1 USD = {snapshot.fx_krw_per_usd:,.2f} KRW"
    )
    if plan.orders:
        console.print(
            f"Orders: {len(plan.orders)}  |  sell {_krw(plan.total_sell_krw)}  |  "
            f"buy {_krw(plan.total_buy_krw)}  |  turnover "
            f"{_pct(weight_pct(plan.turnover_krw, total))}"
        )


def render_report(console: Console, report) -> None:
    from toss_rebalancer.executor import ExecutionReport

    assert isinstance(report, ExecutionReport)
    table = Table(title="Execution Report")
    table.add_column("Symbol")
    table.add_column("Side")
    table.add_column("Amount $", justify="right")
    table.add_column("Order ID")
    table.add_column("Status")

    for submitted in report.submitted:
        table.add_row(
            submitted.order.symbol,
            str(submitted.order.side),
            _usd(submitted.order.amount_usd),
            submitted.result.order_id,
            submitted.status or "SUBMITTED",
        )
    for failed in report.failed:
        table.add_row(
            failed.order.symbol,
            str(failed.order.side),
            _usd(failed.order.amount_usd),
            "—",
            f"[red]FAILED: {failed.error}[/red]",
        )
    console.print(table)
    if report.aborted_after_failure:
        console.print("[red]Run aborted after a sell-leg failure — no buys were submitted.[/red]")
    if report.skipped_buys_reason:
        console.print(f"[yellow]Buys were not submitted: {report.skipped_buys_reason}[/yellow]")
