from __future__ import annotations

import json
from pathlib import Path

import pytest

from shop.pricing import (
    DISCOUNTS,
    FREE_SHIPPING_THRESHOLD,
    SHIPPING_FEE,
    TAX_RATE,
    PricingError,
    calculate_cart,
    checkout,
)

ROOT = Path(__file__).resolve().parents[1]
CATALOG = {row["id"]: row for row in json.loads((ROOT / "data" / "products.json").read_text(encoding="utf-8"))}


def product(price: float, pid: str = "test-product") -> dict:
    return {"id": pid, "name": pid, "price": price, "stock": 50, "category": "Test"}


def test_empty_cart_is_zero() -> None:
    result = calculate_cart([], CATALOG)
    assert result["subtotal"] == 0
    assert result["shipping"] == 0
    assert result["tax"] == 0
    assert result["total"] == 0


def test_tax_and_shipping_on_small_cart() -> None:
    result = calculate_cart([{"product_id": "test-product", "quantity": 2}], {"test-product": product(10.0)})
    assert result["subtotal"] == 20.0
    assert result["discount"] == 0.0
    assert result["shipping"] == SHIPPING_FEE
    assert result["tax"] == round(20.0 * TAX_RATE, 2)
    assert result["total"] == round(20.0 + SHIPPING_FEE + 20.0 * TAX_RATE, 2)


def test_free_shipping_threshold_uses_discounted_subtotal() -> None:
    at_threshold = calculate_cart([{"product_id": "p", "quantity": 3}], {"p": product(FREE_SHIPPING_THRESHOLD / 3)})
    assert at_threshold["discounted_subtotal"] >= FREE_SHIPPING_THRESHOLD
    assert at_threshold["shipping"] == 0

    below = calculate_cart([{"product_id": "p", "quantity": 1}], {"p": product(FREE_SHIPPING_THRESHOLD - 0.01)})
    assert below["shipping"] == SHIPPING_FEE


def test_discount_is_case_insensitive_and_merchandise_only() -> None:
    catalog = {"p": product(100.0)}
    result = calculate_cart([{"product_id": "p", "quantity": 1}], catalog, code="save10")
    assert result["discount_code"] == "SAVE10"
    assert result["discount"] == 10.0
    assert result["discounted_subtotal"] == 90.0
    assert result["tax"] == round(90.0 * TAX_RATE, 2)
    assert result["total"] == round(90.0 + result["tax"], 2)


def test_kiosk5_and_unknown_codes() -> None:
    catalog = {"p": product(40.0)}
    result = calculate_cart([{"product_id": "p", "quantity": 1}], catalog, code="KIOSK5")
    assert result["discount"] == 2.0
    assert set(DISCOUNTS) == {"SAVE10", "KIOSK5"}
    with pytest.raises(PricingError):
        calculate_cart([{"product_id": "p", "quantity": 1}], catalog, code="NOPE")


@pytest.mark.parametrize(
    "items",
    [
        [{"product_id": "missing", "quantity": 1}],
        [{"product_id": "test-product", "quantity": 0}],
        [{"product_id": "test-product", "quantity": 100}],
        [{"product_id": "test-product", "quantity": True}],
        [{"quantity": 1}],
        "not-a-list",
    ],
)
def test_invalid_cart_input_raises(items) -> None:
    with pytest.raises(PricingError):
        calculate_cart(items, {"test-product": product(10.0)})


def test_stock_is_enforced() -> None:
    low = product(10.0)
    low["stock"] = 2
    with pytest.raises(PricingError):
        calculate_cart([{"product_id": "low", "quantity": 3}], {"low": low})


def test_duplicate_lines_merge_before_stock_check() -> None:
    low = product(10.0)
    low["stock"] = 2
    with pytest.raises(PricingError):
        calculate_cart(
            [{"product_id": "low", "quantity": 1}, {"product_id": "low", "quantity": 2}],
            {"low": low},
        )


def test_checkout_requires_customer_and_returns_order() -> None:
    catalog = {"p": product(25.0)}
    payload = {
        "items": [{"product_id": "p", "quantity": 2}],
        "code": "SAVE10",
        "customer": {"name": "Ada Lovelace", "email": "ada@example.com", "address": "12 Analytical Engine Way"},
    }
    order = checkout(payload, catalog)
    assert order["order_id"].startswith("KIOSK-")
    assert order["customer"]["email"] == "ada@example.com"
    assert order["total"] == round(45.0 + SHIPPING_FEE + 45.0 * TAX_RATE, 2)
    first = checkout(payload, catalog)["order_id"]
    assert first == order["order_id"]

    with pytest.raises(PricingError):
        checkout({**payload, "customer": {"name": "", "email": "bad", "address": ""}}, catalog)
