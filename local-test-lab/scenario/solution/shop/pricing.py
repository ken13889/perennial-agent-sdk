"""Pure pricing rules for the Kiosk Shop.

The browser mirrors these rules for display. The server is authoritative: every
checkout is re-priced here before an order is returned.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any, Iterable

TAX_RATE = 0.0825
FREE_SHIPPING_THRESHOLD = 75.0
SHIPPING_FEE = 6.95
DISCOUNTS = {"SAVE10": 0.10, "KIOSK5": 0.05}
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class PricingError(ValueError):
    """Raised when cart input, a product, or a discount code is invalid."""


def money(value: float) -> float:
    """Round a money value to two decimal places, rejecting non-finite input."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise PricingError("money value must be a finite number")
    return round(float(value) + 1e-9, 2)


def _normalize_code(code: str | None) -> str | None:
    if code is None:
        return None
    if not isinstance(code, str):
        raise PricingError("discount code must be text")
    normalized = code.strip().upper()
    return normalized or None


def _product(pid: str, catalog: dict[str, dict[str, Any]]) -> dict[str, Any]:
    product = catalog.get(pid)
    if not isinstance(product, dict):
        raise PricingError(f"unknown product: {pid}")
    price = product.get("price")
    if isinstance(price, bool) or not isinstance(price, (int, float)) or not math.isfinite(price) or price < 0:
        raise PricingError(f"product has an invalid price: {pid}")
    return product


def build_lines(items: Iterable[dict[str, Any]], catalog: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Validate cart items, merge duplicate products, and return priced lines."""
    if not isinstance(items, (list, tuple)):
        raise PricingError("items must be a list")

    merged: dict[str, int] = {}
    for item in items:
        if not isinstance(item, dict):
            raise PricingError("each cart item must be an object")
        pid = item.get("product_id")
        quantity = item.get("quantity")
        if not isinstance(pid, str) or not pid.strip():
            raise PricingError("each cart item requires product_id")
        if isinstance(quantity, bool) or not isinstance(quantity, int) or not 1 <= quantity <= 99:
            raise PricingError("quantity must be an integer from 1 to 99")
        merged[pid] = merged.get(pid, 0) + quantity
        if merged[pid] > 99:
            raise PricingError("quantity must be an integer from 1 to 99")

    lines: list[dict[str, Any]] = []
    for pid, quantity in merged.items():
        product = _product(pid, catalog)
        stock = product.get("stock", 0)
        if isinstance(stock, bool) or not isinstance(stock, int):
            raise PricingError(f"product has invalid stock: {pid}")
        if quantity > stock:
            raise PricingError(f"not enough stock for {product.get('name', pid)}")
        unit_price = money(float(product["price"]))
        lines.append(
            {
                "product_id": pid,
                "name": str(product.get("name", pid)),
                "unit_price": unit_price,
                "quantity": quantity,
                "line_total": money(unit_price * quantity),
            }
        )
    return lines


def calculate_cart(
    items: Iterable[dict[str, Any]],
    catalog: dict[str, dict[str, Any]],
    code: str | None = None,
) -> dict[str, Any]:
    """Return the complete priced cart object."""
    normalized = _normalize_code(code)
    if normalized is not None and normalized not in DISCOUNTS:
        raise PricingError(f"unknown discount code: {normalized}")

    lines = build_lines(items, catalog)
    subtotal = money(sum(line["line_total"] for line in lines))
    rate = DISCOUNTS.get(normalized, 0.0) if normalized else 0.0
    discount = money(subtotal * rate)
    discounted_subtotal = money(subtotal - discount)
    shipping = 0.0 if not lines or discounted_subtotal >= FREE_SHIPPING_THRESHOLD else SHIPPING_FEE
    shipping = money(shipping)
    tax = money(discounted_subtotal * TAX_RATE)
    total = money(discounted_subtotal + shipping + tax)

    return {
        "lines": lines,
        "item_count": sum(line["quantity"] for line in lines),
        "subtotal": subtotal,
        "discount_code": normalized,
        "discount_rate": rate,
        "discount": discount,
        "discounted_subtotal": discounted_subtotal,
        "shipping": shipping,
        "tax": tax,
        "total": total,
        "currency": "USD",
    }


def validate_customer(customer: Any) -> dict[str, str]:
    """Validate and normalize the checkout customer."""
    if not isinstance(customer, dict):
        raise PricingError("customer is required")
    name = customer.get("name")
    email = customer.get("email")
    address = customer.get("address")
    if not isinstance(name, str) or len(name.strip()) < 2:
        raise PricingError("customer name must contain at least 2 characters")
    if not isinstance(email, str) or not EMAIL_RE.match(email.strip()):
        raise PricingError("customer email is invalid")
    if not isinstance(address, str) or len(address.strip()) < 5:
        raise PricingError("customer address must contain at least 5 characters")
    return {"name": name.strip(), "email": email.strip().lower(), "address": address.strip()}


def checkout(payload: dict[str, Any], catalog: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Validate a checkout payload and return a deterministic order object."""
    if not isinstance(payload, dict):
        raise PricingError("checkout payload must be an object")
    customer = validate_customer(payload.get("customer"))
    cart = calculate_cart(payload.get("items", []), catalog, payload.get("code"))
    identity = json.dumps(
        {"items": payload.get("items", []), "code": cart["discount_code"], "customer": customer},
        sort_keys=True,
        separators=(",", ":"),
    )
    order_id = "KIOSK-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:10].upper()
    return {**cart, "customer": customer, "order_id": order_id}
