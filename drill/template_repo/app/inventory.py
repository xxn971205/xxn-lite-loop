"""Pure-stdlib store inventory domain model, summary, export, and role checks."""

from __future__ import annotations

import csv
import io
import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

VALID_ROLES: frozenset[str] = frozenset({"clerk", "manager"})
EXPORT_ROLES: frozenset[str] = frozenset({"manager"})
TWO_PLACES = Decimal("0.01")


def quantize_money(value: Decimal | int | float | str) -> Decimal:
    """Convert numeric input to exact two-decimal money value without truncation."""
    if isinstance(value, bool):
        raise ValueError("unit_price must be a number, not bool")
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"invalid unit_price: {value!r}") from exc
    if not dec.is_finite() or dec < Decimal("0"):
        raise ValueError(f"unit_price must be a non-negative finite number: {value!r}")
    return dec.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def validate_role(role: str, *, allowed: frozenset[str] = VALID_ROLES) -> str:
    """Validate caller role against allowed store roles."""
    cleaned = str(role or "").strip().lower()
    if cleaned not in VALID_ROLES:
        raise PermissionError(f"unknown role: {role!r}")
    if cleaned not in allowed:
        raise PermissionError(f"role {cleaned!r} is not authorized for this operation")
    return cleaned


@dataclass(frozen=True)
class InventoryItem:
    sku: str
    name: str
    store_code: str
    quantity: int
    unit_price: Decimal

    @property
    def line_total(self) -> Decimal:
        return (self.unit_price * self.quantity).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku": self.sku,
            "name": self.name,
            "store_code": self.store_code,
            "quantity": self.quantity,
            "unit_price": f"{self.unit_price:.2f}",
            "line_total": f"{self.line_total:.2f}",
        }


class InventoryStore:
    """In-memory store inventory ledger with exact Decimal arithmetic."""

    def __init__(self) -> None:
        self._items: list[InventoryItem] = []

    def add_item(
        self,
        *,
        sku: str,
        name: str,
        store_code: str,
        quantity: int,
        unit_price: Decimal | int | float | str,
        role: str = "clerk",
    ) -> InventoryItem:
        validate_role(role, allowed=VALID_ROLES)
        clean_sku = str(sku or "").strip()
        clean_name = str(name or "").strip()
        clean_store = str(store_code or "").strip()
        if not clean_sku:
            raise ValueError("sku is required")
        if not clean_name:
            raise ValueError("name is required")
        if not clean_store:
            raise ValueError("store_code is required")
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 0:
            raise ValueError("quantity must be a non-negative integer")
        price = quantize_money(unit_price)
        item = InventoryItem(
            sku=clean_sku,
            name=clean_name,
            store_code=clean_store,
            quantity=quantity,
            unit_price=price,
        )
        self._items.append(item)
        return item

    def list_items(self, *, store_code: str | None = None) -> list[InventoryItem]:
        if store_code is None or not store_code.strip():
            return list(self._items)
        target = store_code.strip()
        return [item for item in self._items if item.store_code == target]

    def summarize_by_store(self) -> dict[str, dict[str, Any]]:
        summary: dict[str, dict[str, Any]] = {}
        totals_by_store: dict[str, Decimal] = {}
        for item in self._items:
            bucket = summary.setdefault(
                item.store_code,
                {"store_code": item.store_code, "item_count": 0, "total_quantity": 0, "total_amount": "0.00"},
            )
            bucket["item_count"] += 1
            bucket["total_quantity"] += item.quantity
            totals_by_store[item.store_code] = (
                totals_by_store.get(item.store_code, Decimal("0.00")) + item.line_total
            ).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        for code, total in totals_by_store.items():
            summary[code]["total_amount"] = f"{total:.2f}"
        return dict(sorted(summary.items()))

    def export_json(self, *, store_code: str | None = None, role: str = "manager") -> str:
        validate_role(role, allowed=EXPORT_ROLES)
        items = self.list_items(store_code=store_code)
        grand_total = sum((item.line_total for item in items), Decimal("0.00")).quantize(
            TWO_PLACES, rounding=ROUND_HALF_UP
        )
        payload = {
            "items": [item.to_dict() for item in items],
            "grand_total": f"{grand_total:.2f}",
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)

    def export_csv(self, *, store_code: str | None = None, role: str = "manager") -> str:
        validate_role(role, allowed=EXPORT_ROLES)
        items = self.list_items(store_code=store_code)
        buf = io.StringIO(newline="")
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow(["sku", "name", "store_code", "quantity", "unit_price", "line_total"])
        for item in items:
            writer.writerow(
                [
                    item.sku,
                    item.name,
                    item.store_code,
                    item.quantity,
                    f"{item.unit_price:.2f}",
                    f"{item.line_total:.2f}",
                ]
            )
        return buf.getvalue()
