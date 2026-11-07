# Kiosk Shop

Zero-dependency coffee-gear storefront.

## API

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/products` | Catalog JSON |
| GET | `/api/health` | Health probe (TODO) |
| POST | `/api/checkout` | Validate cart + customer, return order (TODO) |

## Verification

```sh
python -m pytest -q shop/tests
python shop/server.py --self-test
```

## Implementation notes

- Pricing rules are pure functions in `pricing.py`.
- The browser mirrors the same rules; the server remains authoritative.
- The seed intentionally ships with failing tests.
