"""Pure pricing rules for the Kiosk Shop.

TODO: implement the rules described in TASK.md. Every function currently raises
NotImplementedError so the initial test run is red on purpose.
"""
from __future__ import annotations

from typing import Any, Iterable

TAX_RATE = 0.0825
FREE_SHIPPING_THRESHOLD = 75.0
SHIPPING_FEE = 6.95
DISCOUNTS = {"SAVE10": 0.10, "KIOSK5": 0.05}


class PricingError(ValueError):
    """Raised when cart input, a product, or a discount code is invalid."""


def money(value: float) -> float:
    """Round a money value to two decimal places."""
    raise NotImplementedError


def build_lines(items: Iterable[dict[str, Any]], catalog: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Validate cart items and return priced line items."""
    raise NotImplementedError


def calculate_cart(items: Iterable[dict[str, Any]], catalog: dict[str, dict[str, Any]], code: str | None = None) -> dict[str, Any]:
    """Return the complete priced cart object."""
    raise NotImplementedError


def validate_customer(customer: Any) -> dict[str, str]:
    """Validate and normalize the checkout customer."""
    raise NotImplementedError


def checkout(payload: dict[str, Any], catalog: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Validate a checkout payload and return the order object."""
    raise NotImplementedError
