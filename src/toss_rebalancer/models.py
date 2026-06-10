"""Tolerant pydantic models for the Toss OpenAPI wire shapes we consume.

All money/quantity fields are Decimal. Models ignore unknown fields so API
additions never break parsing; *missing* critical data is handled fail-closed
downstream in snapshot assembly, not here.
"""

from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator

_TOLERANT = ConfigDict(populate_by_name=True, extra="ignore")

#: Order.status values that mean the order will not fill any further.
TERMINAL_ORDER_STATUSES = frozenset({"FILLED", "CANCELED", "REJECTED", "EXPIRED"})


class Account(BaseModel):
    """GET /api/v1/accounts item; account_seq goes in X-Tossinvest-Account."""

    model_config = _TOLERANT

    account_no: str | None = Field(default=None, alias="accountNo")
    account_seq: str | None = Field(default=None, alias="accountSeq")
    account_type: str | None = Field(default=None, alias="accountType")

    @field_validator("account_no", "account_seq", mode="before")
    @classmethod
    def _stringify(cls, v: object) -> object:
        # The live API returns accountSeq as an integer.
        return str(v) if isinstance(v, int) else v


class MarketValue(BaseModel):
    model_config = _TOLERANT

    purchase_amount: Decimal | None = Field(default=None, alias="purchaseAmount")
    amount: Decimal | None = None
    amount_after_cost: Decimal | None = Field(default=None, alias="amountAfterCost")


class Holding(BaseModel):
    """GET /api/v1/holdings item. Prices/values are in the native currency."""

    model_config = _TOLERANT

    symbol: str
    name: str | None = None
    market_country: str | None = Field(default=None, alias="marketCountry")
    currency: str | None = None
    quantity: Decimal | None = None
    last_price: Decimal | None = Field(default=None, alias="lastPrice")
    average_purchase_price: Decimal | None = Field(
        default=None, alias="averagePurchasePrice"
    )
    market_value: MarketValue | None = Field(default=None, alias="marketValue")


class BuyingPower(BaseModel):
    """GET /api/v1/buying-power. Note: the endpoint takes no currency param."""

    model_config = _TOLERANT

    currency: str | None = None
    cash_buying_power: Decimal | None = Field(default=None, alias="cashBuyingPower")


class Price(BaseModel):
    """GET /api/v1/prices item."""

    model_config = _TOLERANT

    symbol: str
    last_price: Decimal | None = Field(default=None, alias="lastPrice")
    currency: str | None = None


class ExchangeRate(BaseModel):
    """GET /api/v1/exchange-rate."""

    model_config = _TOLERANT

    base_currency: str | None = Field(default=None, alias="baseCurrency")
    quote_currency: str | None = Field(default=None, alias="quoteCurrency")
    rate: Decimal | None = None


class MarketDay(BaseModel):
    model_config = _TOLERANT

    date: str | None = None
    is_open: bool | None = Field(default=None, alias="open")


class MarketCalendar(BaseModel):
    """GET /api/v1/market-calendar/{KR|US}."""

    model_config = _TOLERANT

    today: MarketDay | None = None
    previous_business_day: MarketDay | None = Field(
        default=None, alias="previousBusinessDay"
    )
    next_business_day: MarketDay | None = Field(default=None, alias="nextBusinessDay")


class SellableQuantity(BaseModel):
    """GET /api/v1/sellable-quantity (US may be fractional)."""

    model_config = _TOLERANT

    symbol: str | None = None
    sellable_quantity: Decimal | None = Field(default=None, alias="sellableQuantity")


class OrderResult(BaseModel):
    """POST /api/v1/orders success body."""

    model_config = _TOLERANT

    order_id: str = Field(alias="orderId")
    client_order_id: str | None = Field(default=None, alias="clientOrderId")


class OrderExecution(BaseModel):
    model_config = _TOLERANT

    filled_quantity: Decimal | None = Field(default=None, alias="filledQuantity")
    average_filled_price: Decimal | None = Field(
        default=None, alias="averageFilledPrice"
    )
    filled_amount: Decimal | None = Field(default=None, alias="filledAmount")


class OrderStatusInfo(BaseModel):
    """GET /api/v1/orders/{orderId}."""

    model_config = _TOLERANT

    order_id: str = Field(alias="orderId")
    symbol: str | None = None
    side: str | None = None
    status: str | None = None
    client_order_id: str | None = Field(default=None, alias="clientOrderId")
    execution: OrderExecution | None = None

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_ORDER_STATUSES
