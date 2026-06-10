"""Typer CLI: inspect / plan / rebalance."""

import asyncio
import json
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import typer
from rich.console import Console

from toss_rebalancer import api
from toss_rebalancer.client import TossClient, TossError
from toss_rebalancer.config import ConfigError, load_config
from toss_rebalancer.engine import PlanError
from toss_rebalancer.executor import SafetyGateError
from toss_rebalancer.settings import Settings
from toss_rebalancer.snapshot import SnapshotError

app = typer.Typer(no_args_is_help=True, add_completion=False)
console = Console()


def _run(main: Callable[[TossClient], Awaitable[None]]) -> None:
    """Build settings + client, run an async command, render errors compactly."""

    async def wrapper() -> None:
        try:
            settings = Settings()
        except Exception as exc:
            console.print(f"[red]settings error:[/red] {exc}")
            raise typer.Exit(1) from exc
        # Force IPv4: Toss allowlists registered IPv4 addresses, but macOS
        # prefers IPv6 (the API host has AAAA records), which the API rejects
        # with 401 unidentified-client.
        transport = httpx.AsyncHTTPTransport(local_address="0.0.0.0")
        async with httpx.AsyncClient(timeout=30.0, transport=transport) as http:
            client = TossClient(settings, http)
            await main(client)

    try:
        asyncio.run(wrapper())
    except (TossError, ConfigError, SnapshotError, PlanError, SafetyGateError) as exc:
        console.print(f"[red]error:[/red] {exc}")
        raise typer.Exit(1) from exc


def _print_json(title: str, payload: Any) -> None:
    console.rule(title)
    console.print_json(json.dumps(payload, ensure_ascii=False, default=str))


@app.command()
def inspect() -> None:
    """Read-only dump of accounts, holdings, raw buying-power and FX rate."""

    async def main(client: TossClient) -> None:
        accounts = await client.get("/api/v1/accounts", group="account")
        _print_json("GET /api/v1/accounts", accounts)

        holdings = await client.get("/api/v1/holdings", account=True, group="asset")
        _print_json("GET /api/v1/holdings", holdings)

        for currency in ("KRW", "USD"):
            buying_power = await client.get(
                "/api/v1/buying-power",
                params={"currency": currency},
                account=True,
                group="asset",
            )
            _print_json(f"GET /api/v1/buying-power?currency={currency}", buying_power)

        rate = await api.get_usd_krw_rate(client)
        console.rule("GET /api/v1/exchange-rate USD->KRW")
        console.print(f"1 USD = {rate} KRW")

    _run(main)


@app.command()
def plan(
    config: Path = typer.Option(Path("portfolio.yaml"), "--config", "-c", help="Target weights YAML"),
) -> None:
    """Compute and display the rebalancing plan. Never places orders."""

    async def main(client: TossClient) -> None:
        from toss_rebalancer.display import render_plan
        from toss_rebalancer.engine import compute_plan
        from toss_rebalancer.snapshot import build_snapshot

        cfg = load_config(config)
        snapshot = await build_snapshot(client, cfg)
        rebalance_plan = compute_plan(snapshot, cfg)
        render_plan(console, rebalance_plan, cfg)

    _run(main)


@app.command()
def rebalance(
    config: Path = typer.Option(Path("portfolio.yaml"), "--config", "-c", help="Target weights YAML"),
    yes: bool = typer.Option(False, "--yes", help="Skip the confirmation prompt"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show the plan only (same as `plan`)"),
    force: bool = typer.Option(False, "--force", help="Bypass the US-market-open check"),
) -> None:
    """Compute the plan, confirm with the user, then place real orders."""

    async def main(client: TossClient) -> None:
        from toss_rebalancer.display import render_plan, render_report
        from toss_rebalancer.engine import compute_plan
        from toss_rebalancer.executor import execute_plan, run_safety_gates
        from toss_rebalancer.snapshot import build_snapshot

        cfg = load_config(config)
        snapshot = await build_snapshot(client, cfg)
        rebalance_plan = compute_plan(snapshot, cfg)
        render_plan(console, rebalance_plan, cfg)

        if dry_run:
            return
        if not rebalance_plan.orders:
            console.print("[green]Nothing to do — portfolio is within bands.[/green]")
            return

        await run_safety_gates(client, rebalance_plan, cfg, force=force)

        if not yes:
            prompt = (
                f"Submit {len(rebalance_plan.orders)} order(s) "
                f"(sell ≈₩{rebalance_plan.total_sell_krw:,.0f}, "
                f"buy ≈₩{rebalance_plan.total_buy_krw:,.0f})?"
            )
            if not typer.confirm(prompt, default=False):
                console.print("Aborted — no orders were sent.")
                return

        report = await execute_plan(client, rebalance_plan, console=console)
        render_report(console, report)
        if report.failed or report.aborted_after_failure:
            raise typer.Exit(1)

    _run(main)


if __name__ == "__main__":
    sys.exit(app())
