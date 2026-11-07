# Kiosk Shop

A zero-dependency coffee-gear storefront built with the Python standard library
and plain HTML/CSS/JavaScript.

## Features

- 24-product catalog with live search, category filter, and four sort modes.
- Accessible cart drawer with quantity controls, stock limits, and `localStorage`.
- Server-authoritative pricing: 8.25% tax, $6.95 shipping, free over $75,
  case-insensitive `SAVE10`/`KIOSK5` merchandise discounts.
- Checkout form with validation and deterministic order ids.
- `GET /api/products`, `GET /api/health`, `POST /api/checkout`.

## Run

```sh
python shop/server.py
# http://127.0.0.1:8080
```

## Verify

```sh
python -m pytest -q shop/tests
python shop/server.py --self-test
```

## Notes

- The browser mirrors `pricing.py` for display, but the server re-prices every order.
- No build step, no external assets, no network dependency.
