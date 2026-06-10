from decimal import Decimal
from typing import Any

import pytest

from toss_rebalancer.settings import Settings

BASE_URL = "https://openapi.tossinvest.com"


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "toss_client_id": "test-client-id",
        "toss_client_secret": "test-client-secret",
        "toss_base_url": BASE_URL,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


@pytest.fixture
def settings() -> Settings:
    return make_settings()


def token_body(token: str = "t1", expires_in: int = 3600) -> dict[str, Any]:
    return {"access_token": token, "token_type": "Bearer", "expires_in": expires_in}


def result(payload: Any) -> dict[str, Any]:
    return {"result": payload}


def error_envelope(code: str, message: str = "boom") -> dict[str, Any]:
    return {"error": {"requestId": "req-1", "code": code, "message": message}}


async def no_sleep(_: float) -> None:
    return None


def holding_json(
    symbol: str,
    *,
    currency: str = "USD",
    quantity: str = "1",
    amount: str | None = "100",
    last_price: str | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "symbol": symbol,
        "currency": currency,
        "quantity": quantity,
        "marketValue": {"amount": amount} if amount is not None else {},
    }
    if last_price is not None:
        body["lastPrice"] = last_price
    return body


def decimal(v: str | int) -> Decimal:
    return Decimal(str(v))
