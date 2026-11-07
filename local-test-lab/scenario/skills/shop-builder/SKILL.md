# Skill: shop-builder

Use this skill when completing the Kiosk Shop task in `/workspace`.

## Read first

1. `/workspace/TASK.md`
2. `/workspace/README.md`
3. `/workspace/shop/data/products.json`
4. `/workspace/shop/pricing.py`
5. `/workspace/shop/tests/test_shop.py`

## Implementation order

1. Write `shop/pricing.py` first. Keep all money rounding in a single helper.
2. Add `shop/__init__.py` and `shop/tests/__init__.py` if imports are awkward.
3. Run `python -m pytest -q shop/tests`. Fix every failure before touching the UI.
4. Write `shop/server.py`: safe static paths, JSON content types, request size
   limit, `POST /api/checkout`, and `--self-test`.
5. Write `shop/index.html`, `shop/styles.css`, and `shop/app.js`.
6. Re-run the tests and the offline self-test.
7. Print an inventory and a final handoff.

## Important

- Never start a long-running HTTP server in a tool command. Use `--self-test`.
- The server must re-price the cart; never trust browser totals.
- Discounts apply to merchandise only, before tax and shipping.
- Shipping is free when the **discounted merchandise subtotal** is at least $75.
- An empty cart must total $0.00.
- Keep the app dependency-free and offline-capable.
