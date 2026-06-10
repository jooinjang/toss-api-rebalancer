from decimal import Decimal
from pathlib import Path

import pytest

from toss_rebalancer.config import ConfigError, PortfolioConfig, load_config


def make_config(targets: dict, settings: dict | None = None) -> PortfolioConfig:
    raw: dict = {"targets": targets}
    if settings is not None:
        raw["settings"] = settings
    return PortfolioConfig.model_validate(raw)


def test_valid_config_loads_decimals():
    cfg = make_config({"cash": 40, "NVDA": 10, "TSLA": 10, "GOOGL": 10, "AVGO": 5, "MSFT": 25})
    assert cfg.cash_pct == Decimal(40)
    assert cfg.stock_targets["NVDA"] == Decimal(10)
    assert all(isinstance(w, Decimal) for w in cfg.targets.values())


def test_yaml_float_weights_do_not_leak_float_noise():
    cfg = make_config({"cash": 40.5, "NVDA": 59.5})
    assert cfg.targets["NVDA"] == Decimal("59.5")
    assert sum(cfg.targets.values()) == Decimal(100)


def test_sum_not_100_rejected():
    with pytest.raises(ConfigError, match="sum to exactly 100"):
        make_config({"cash": 40, "NVDA": 10})


def test_missing_cash_rejected():
    with pytest.raises(ConfigError, match='explicit "cash"'):
        make_config({"NVDA": 50, "TSLA": 50})


def test_negative_weight_rejected():
    with pytest.raises(ConfigError, match="must be >= 0"):
        make_config({"cash": 110, "NVDA": -10})


def test_kr_symbol_rejected():
    with pytest.raises(ConfigError, match="KR symbols"):
        make_config({"cash": 50, "005930": 50})


def test_invalid_symbol_rejected():
    with pytest.raises(ConfigError, match="not a valid US ticker"):
        make_config({"cash": 50, "nvda!": 50})


def test_dotted_symbol_allowed():
    cfg = make_config({"cash": 50, "BRK.B": 50})
    assert "BRK.B" in cfg.stock_targets


def test_settings_defaults():
    cfg = make_config({"cash": 100})
    assert cfg.settings.min_order_krw == Decimal("10000")
    assert cfg.settings.band_pct == Decimal("0.5")
    assert cfg.settings.max_order_krw is None


def test_settings_validation():
    with pytest.raises(ConfigError, match="max_turnover_pct"):
        make_config({"cash": 100}, {"max_turnover_pct": 0})


def test_load_config_from_yaml(tmp_path: Path):
    p = tmp_path / "portfolio.yaml"
    p.write_text(
        "targets:\n  cash: 40\n  NVDA: 60\nsettings:\n  min_order_krw: 5000\n",
        encoding="utf-8",
    )
    cfg = load_config(p)
    assert cfg.targets["NVDA"] == Decimal(60)
    assert cfg.settings.min_order_krw == Decimal(5000)


def test_load_config_missing_file(tmp_path: Path):
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "nope.yaml")


def test_repo_example_config_is_valid():
    cfg = load_config(Path(__file__).parent.parent / "portfolio.yaml")
    assert sum(cfg.targets.values()) == Decimal(100)
