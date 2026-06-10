import pytest
import typer

from toss_rebalancer.cli import _run
from toss_rebalancer.engine import PlanError
from toss_rebalancer.executor import SafetyGateError
from toss_rebalancer.snapshot import SnapshotError


@pytest.mark.parametrize(
    "exc",
    [
        SnapshotError("missing price"),
        PlanError("infeasible plan"),
        SafetyGateError("market closed"),
    ],
)
def test_run_renders_domain_errors_as_cli_exit(exc):
    async def main(_client):
        raise exc

    with pytest.raises(typer.Exit) as raised:
        _run(main)

    assert raised.value.exit_code == 1
