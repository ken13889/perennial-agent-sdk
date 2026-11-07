from __future__ import annotations

import json
from pathlib import Path

import pytest

from shop import server
from shop.pricing import PricingError


ROOT = Path(__file__).resolve().parents[1]


def test_catalog_is_indexed_by_id() -> None:
    assert len(server.CATALOG) == len(server.CATALOG_RAW)
    assert all(row["id"] == key for key, row in server.CATALOG.items())


def test_content_types_cover_the_static_app() -> None:
    assert server._content_type(ROOT / "app.js").startswith("text/javascript")
    assert server._content_type(ROOT / "styles.css").startswith("text/css")
    assert server._content_type(ROOT / "index.html").startswith("text/html")


def test_checkout_via_server_catalog() -> None:
    payload = {
        "items": [{"product_id": "p-005", "quantity": 2}],
        "customer": {"name": "Grace Hopper", "email": "grace@example.com", "address": "1 Compiler Lane"},
    }
    order = server.checkout(payload, server.CATALOG)
    assert order["total"] > 0
    assert order["order_id"].startswith("KIOSK-")


def test_out_of_stock_product_is_rejected() -> None:
    payload = {
        "items": [{"product_id": "p-009", "quantity": 1}],
        "customer": {"name": "Grace Hopper", "email": "grace@example.com", "address": "1 Compiler Lane"},
    }
    with pytest.raises(PricingError):
        server.checkout(payload, server.CATALOG)


def test_catalog_file_is_machine_readable() -> None:
    rows = json.loads((ROOT / "data" / "products.json").read_text(encoding="utf-8"))
    assert len(rows) >= 20
    assert all({"id", "name", "price", "stock", "category"} <= set(row) for row in rows)
