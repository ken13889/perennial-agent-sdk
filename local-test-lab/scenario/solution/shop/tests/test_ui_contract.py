"""Structural contract for the storefront UI.

These checks encode the task's definition of done for the browser side. They are
deliberately structural (required controls, ids, and behaviours) rather than pixel
or framework specific, so the implementation is free to differ in style.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

REQUIRED_HTML = {
    "search control": 'id="search"',
    "category filter": 'id="category"',
    "sort control": 'id="sort"',
    "product grid": 'id="product-grid"',
    "cart panel": 'id="cart-panel"',
    "checkout form": 'id="checkout-form"',
}
REQUIRED_JS = (
    "localStorage",
    "addToCart",
    "priceCart",
    "api/checkout",
    "TAX_RATE",
    "SHIPPING_FEE",
    "DISCOUNTS",
)


def read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def test_markup_provides_every_required_control() -> None:
    html = read("index.html")
    missing = [label for label, needle in REQUIRED_HTML.items() if needle not in html]
    assert not missing, f"index.html is missing: {missing}"


def test_client_implements_cart_pricing_and_checkout() -> None:
    script = read("app.js")
    missing = [needle for needle in REQUIRED_JS if needle not in script]
    assert not missing, f"app.js is missing: {missing}"


def test_client_does_not_discard_the_catalog() -> None:
    """A common wrong answer empties the fetched product list."""
    script = read("app.js")
    for bad in ("products.length = 0", "products = [];"):
        assert bad not in script, f"app.js discards products via {bad!r}"


def test_styles_define_responsive_layout() -> None:
    css = read("styles.css")
    assert "@media" in css, "styles.css has no responsive breakpoint"
    assert any(token in css for token in ("grid-template-columns", ":focus-visible")), (
        "styles.css defines neither a grid layout nor visible focus styles"
    )
