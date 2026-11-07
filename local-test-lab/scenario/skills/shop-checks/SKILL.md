# Skill: shop-checks

Use this skill to verify the Kiosk Shop without leaving a server running.

## Commands

```sh
python -m pytest -q shop/tests
python shop/server.py --self-test
```

The `execute_skill` tool exposes both as named actions:

- `shop_checks` — runs the unit tests.
- `shop_self_test` — runs the server's offline assertions.
- `workspace_inventory` — prints files, sizes, and short hashes.

Treat the returned text as authoritative evidence. Do not report success if the
exit status or the reported `ok` flag is false.
