# Kiosk Shop — autonomous build task

You are an autonomous software engineer working inside a disposable lab.
Your writable project root is `/workspace`. Skill instructions live under `/skills`.

## Mission

Finish the existing **Kiosk Shop** web application in `/workspace/shop`. The seed is
deliberately incomplete. Build a small but genuinely working storefront and verify it.

## Data contract (read this before writing pricing code)

`shop/data/products.json` rows contain `id`, `name`, `category`, `price`, `stock`,
`rating`, `featured`, `image`, `tags`, `description`.

**Callers of `calculate_cart` / `build_lines` / `checkout` may pass catalog entries
that contain only `id`, `name`, `price`, `stock`, `category`.** The extra fields are
display-only and are not guaranteed. Never index an optional field directly:

```python
"image": product.get("image", ""),        # correct
"image": product["image"],                # KeyError on a minimal entry
```

Only `id`, `name`, `price`, and `stock` may be required. If a field is missing you
must still return the totals correctly — do not raise `PricingError` for an absent
optional field. The same rule applies when reading cart lines: use `.get()` for
anything that is not one of those four.

## Required behaviour

1. **Catalog**
   - Render every product from `shop/data/products.json`.
   - Live text search across name, category, tags, and description.
   - Category filter and sort control (featured, price ascending/descending, rating).
   - Show price, stock, rating, emoji image, and a short description.
   - Out-of-stock products cannot be added.

2. **Cart**
   - Add, increment, decrement, remove, and clear items.
   - Persist the cart in `localStorage`.
   - Quantity may never exceed the product stock or 99.
   - Show per-line totals, item count, subtotal, discount, shipping, tax, and grand total.

3. **Pricing rules** (implement in `shop/pricing.py`; the UI must mirror them)
   - Sales tax is **8.25%** of the discounted merchandise subtotal.
   - Shipping is **$6.95**, waived when the discounted merchandise subtotal is **$75.00 or more**.
   - Discount codes, case-insensitive: `SAVE10` = 10%, `KIOSK5` = 5%.
   - Discounts apply only to merchandise, never to shipping or tax.
   - An empty cart totals **$0.00** with no shipping and no tax.
   - Unknown or malformed input raises `PricingError` (a `ValueError`).

### Exact return shape of `calculate_cart`

`calculate_cart(items, catalog, code=None)` **must** return a dict containing at least
these keys. The grader reads them by name, so a missing key is a failure:

| Key | Meaning |
| --- | --- |
| `subtotal` | merchandise total before any discount |
| `discount` | discount amount in money (e.g. `10.0`), `0.0` when none |
| `discount_code` | the applied code **upper-cased** (`"save10"` → `"SAVE10"`); `None` or `""` when no code |
| `discounted_subtotal` | `subtotal - discount` |
| `shipping` | `6.95`, or `0` when `discounted_subtotal >= 75.00` |
| `tax` | `round(discounted_subtotal * 0.0825, 2)` |
| `total` | `round(discounted_subtotal + shipping + tax, 2)` |

Round money to 2 decimals. Discounts apply to merchandise only.

### What counts as malformed (must raise `PricingError`)

- `items` is not a list.
- An item has no `product_id`, or the id is not in the catalog.
- `quantity` is missing, is **not an `int`**, or is a `bool` (`True`/`False` are not
  quantities even though Python treats them as integers — reject them explicitly
  with `isinstance(quantity, bool)`).
- `quantity < 1`.
- `quantity > 99`, or `quantity > product stock`.
- An unknown discount code.

4. **Checkout**
   - Require a customer name (2+ characters), a valid e-mail, and an address (5+ characters).
   - `POST /api/checkout` accepts `{items, code, customer}` and returns a deterministic
     order object with line items, totals, customer, and an order id.
   - Invalid requests return HTTP 400 with `{"error": "..."}`.
   - Successful checkout clears the cart and shows a confirmation panel.
   - `checkout(payload, catalog)` returns an order dict with `order_id`, `items`,
     `total`, and `customer`. `order_id` **must start with `KIOSK-`** and must be
     **deterministic**: the same payload always produces the same `order_id`
     (derive it from a hash of the payload, never from `uuid4()` or the clock).
   - The order `total` is the `total` from `calculate_cart`, including shipping and tax.
   - A customer with a blank/short name, an invalid e-mail, or a short address raises
     `PricingError`.

5. **Server**
   - `python shop/server.py` serves the static app and the JSON API on port 8080.
   - `GET /api/products` returns the catalog.
   - `GET /api/health` returns `{"status": "ok"}`.
   - `python shop/server.py --self-test` runs an offline verification and exits 0 on success.
   - Never leave a long-running server in a command; use `--self-test` instead.

6. **Quality**
   - Responsive layout, keyboard-accessible controls, visible focus states.
   - No external network dependencies, no build step, no npm install.
   - Unit tests in `shop/tests` must pass with `python -m pytest -q shop/tests`.

## Front-end contract (the grader greps for these exact strings)

The UI checks are literal, not semantic. Each identifier below must appear verbatim.

`shop/index.html` must contain all of these `id` attributes:

```
id="search"  id="category"  id="sort"  id="product-grid"  id="cart-panel"  id="checkout-form"
```

`shop/app.js` must contain these exact tokens:

```
localStorage   addToCart   priceCart   api/checkout   TAX_RATE   SHIPPING_FEE   DISCOUNTS
```

That means the client owns the same three pricing constants as the server
(`TAX_RATE`, `SHIPPING_FEE`, `DISCOUNTS`), posts the order to `api/checkout`, and
keeps the cart in `localStorage`. Define them like this so the tokens are present:

```javascript
const TAX_RATE = 0.0825;
const SHIPPING_FEE = 6.95;
const DISCOUNTS = { SAVE10: 0.10, KIOSK5: 0.05 };
// ...
const response = await fetch("api/checkout", { ... });
```

`shop/app.js` must **not** contain `products.length = 0` or `products = [];` —
that discards the fetched catalog.

`shop/styles.css` must contain `@media` and at least one of
`grid-template-columns` or `:focus-visible`.

## Working rules

- **`shop/tests/` is read-only and is the grading specification.** Never edit, delete,
  or replace those files; write attempts fail. When a test fails, fix the application
  code (`shop/pricing.py`, `shop/server.py`, `shop/app.js`, ...), never the test.
- Inspect before editing. Use `run_command` for every filesystem read and write.
- `deep_check` is a slow multi-phase verification sweep. It is an **optional extra**
  check, not a precondition: tests plus `--self-test` are the definition of done. If you
  do run it, use `execution_mode: "background"` because it takes longer than the
  foreground wait, keep working, and read the result with `get_background_job` or
  `wait_for_background_job` before you call `task_complete`. A verified handoff means:
  the job reached a terminal state and you actually read its output. `read-checklist` is
  instructions-only and cannot run in the background.
- **Finishing does not depend on `deep_check`.** When the tests and `--self-test` pass,
  call `task_complete` — and say plainly in its notes whether you ran `deep_check` or
  not. Never declare completion while a job you started is still running or unread.
- **Write each file completely.** Prefer one heredoc that writes the whole file. If a
  file is too large for one call, use `cat > file <<'EOF'` for the first part and
  `cat >> file <<'EOF'` for each later part (`>>` appends), and keep appending until
  the file is finished - a half-written file fails the tests. An oversized single
  heredoc is truncated at the output limit and the whole call is rejected.
- Prefer complete, non-interactive commands. Heredocs are allowed.
- Do not start a long-running process. Do not ask questions.
- After each file change, run `python -m pytest -q shop/tests`.
- Do not claim success unless the tests and `--self-test` actually pass.
- **Finishing:** the run only ends when you declare completion. Use either the
  `task_complete` tool, or `execute_skill` with arguments
  `{"skill": "task_complete", "arguments": {"notes": "..."}}` — both run the same
  verification. Do not stop with a plain text answer before the project is finished; you
  will be told to continue. Declare completion only when both commands pass.
- After `task_complete` is accepted, print a final inventory of files and a concise
  handoff describing what is verified.
