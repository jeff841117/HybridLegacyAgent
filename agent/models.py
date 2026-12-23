"""Agent-side data models. The agent only checks shape and types; the ERP owns the
business rules (that is what lets us demonstrate HTTP 400 fail-fast)."""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from enum import Enum
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


# Technical limits, not business rules: far above any price the ERP accepts (1,000,000), so a price
# that is merely too high still gets the ERP's own HTTP 400. 28 digits is Decimal's default precision;
# beyond it normalize() would round the price or overflow.
MAX_UNIT_PRICE = Decimal("1000000000000")
MAX_UNIT_PRICE_DIGITS = 28


class Route(str, Enum):
    API = "api"
    BROWSER = "browser"
    SKIPPED = "skipped_idempotent"
    NONE = "none"


class Status(str, Enum):
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CIRCUIT_OPEN = "CIRCUIT_OPEN"  # needed the browser while its circuit breaker was open: not attempted


class OrderIn(BaseModel):
    """An order as the new upstream system sends it."""

    model_config = ConfigDict(str_strip_whitespace=True, frozen=True)

    external_order_id: str = Field(min_length=1, max_length=64)
    customer_code: str = Field(min_length=1)
    sku: str = Field(min_length=1)
    quantity: int
    unit_price: Decimal = Field(ge=-MAX_UNIT_PRICE, le=MAX_UNIT_PRICE, max_digits=MAX_UNIT_PRICE_DIGITS)
    order_type: Literal["retail", "wholesale"] = "retail"

    def _price_text(self) -> str:
        return format(self.unit_price.normalize(), "f")

    def payload_hash(self) -> str:
        """SHA-256 of a canonical form: same order content -> same hash, regardless of key order."""
        canonical = json.dumps(
            {
                "external_order_id": self.external_order_id,
                "customer_code": self.customer_code,
                "sku": self.sku,
                "quantity": self.quantity,
                "unit_price": self._price_text(),
                "order_type": self.order_type,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode()).hexdigest()

    def to_erp_api(self) -> dict:
        return {
            "external_id": self.external_order_id,
            "customer_code": self.customer_code,
            "sku": self.sku,
            "quantity": self.quantity,
            "unit_price": self._price_text(),
            "order_type": self.order_type,
        }

    def diff_remote(self, remote: dict) -> list[str]:
        """Names of fields where the order found in the ERP differs from this payload.
        Fields the lookup channel does not expose are skipped."""
        expected = {
            "customer_code": self.customer_code,
            "sku": self.sku,
            "quantity": self.quantity,
            "unit_price": self.unit_price,
            "order_type": self.order_type,
        }
        diffs = []
        for name, want in expected.items():
            got = remote.get(name)
            if got is None:
                continue
            try:
                if name == "unit_price":
                    same = Decimal(str(got)) == want
                elif name == "quantity":
                    same = int(got) == want
                else:
                    same = str(got) == str(want)
            except (ValueError, ArithmeticError):
                same = False
            if not same:
                diffs.append(name)
        return diffs

    def to_web_form(self) -> dict[str, str]:
        """Field values keyed by the legacy form's input names."""
        return {
            "txtExtRef": self.external_order_id,
            "txtCustCode": self.customer_code,
            "txtSku": self.sku,
            "txtQty": str(self.quantity),
            "txtPrice": self._price_text(),
            "ddlOrderType": "W" if self.order_type == "wholesale" else "R",
        }


class SyncResult(BaseModel):
    run_id: str
    order_id: str
    status: Status
    route_used: Route
    attempts: int
    latency_ms: int
    erp_order_no: Optional[str] = None
    duplicate_blocked: bool = False
    fallback_reason: Optional[str] = None
    error_code: Optional[str] = None
    error: Optional[str] = None
    artifact_path: Optional[str] = None  # last screenshot, if any
    artifacts: list[str] = Field(default_factory=list)  # every .png/.html captured for this order

    def log_fields(self) -> dict:
        data = self.model_dump(mode="json")
        data.pop("run_id")
        return data
