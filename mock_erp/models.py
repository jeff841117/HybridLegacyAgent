"""Business validation shared by the REST API and the legacy web form."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

FIELD_LABELS = {
    "external_id": "外部單號",
    "customer_code": "客戶代碼",
    "sku": "料號",
    "quantity": "數量",
    "unit_price": "單價",
    "order_type": "訂單類型",
}

# Legacy web form uses its own field names and type codes.
WEB_FIELD_MAP = {
    "txtExtRef": "external_id",
    "txtCustCode": "customer_code",
    "txtSku": "sku",
    "txtQty": "quantity",
    "txtPrice": "unit_price",
    "ddlOrderType": "order_type",
}
WEB_ORDER_TYPE_CODES = {"R": "retail", "W": "wholesale"}


class OrderCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")

    external_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
    customer_code: str = Field(pattern=r"^C\d{4}$")
    sku: str = Field(pattern=r"^[A-Z]{3}-\d{4}$")
    quantity: int = Field(ge=1, le=9999)
    unit_price: Decimal = Field(gt=0, le=Decimal("1000000"), max_digits=9, decimal_places=2)
    order_type: Literal["retail", "wholesale"]

    @property
    def unit_price_cents(self) -> int:
        return int((self.unit_price * 100).to_integral_value())


def validate_order(data: dict[str, Any]) -> tuple[OrderCreate | None, list[dict[str, str]]]:
    """Return ``(order, [])`` or ``(None, errors)``; errors carry a Chinese message for the web UI."""
    try:
        return OrderCreate.model_validate(data), []
    except ValidationError as exc:
        errors = []
        for err in exc.errors():
            field = str(err["loc"][0]) if err["loc"] else "body"
            label = FIELD_LABELS.get(field, field)
            errors.append({"field": field, "msg": f"{label}格式不正確", "detail": err["msg"]})
        return None, errors
