# Kiosk Shop (seed)

A tiny zero-dependency storefront used as a long-running coding task for the
Continuum agent lab.

## Layout

```
shop/
  data/products.json    catalog (complete)
  pricing.py            pure pricing rules (INCOMPLETE)
  server.py             stdlib HTTP server (partial)
  index.html            storefront shell (placeholder)
  styles.css            base styles (placeholder)
  app.js                catalog/cart UI (placeholder)
  tests/test_shop.py    pricing tests (must pass)
```

## Run the tests

```sh
python -m pytest -q shop/tests
```

## Run the app

```sh
python shop/server.py
# open http://127.0.0.1:8080
```

## Offline verification

```sh
python shop/server.py --self-test
```

## Status

The catalog data is complete. Pricing, checkout, the catalog UI, the cart UI, and
the API checkout route still need to be implemented. See `../TASK.md`.
