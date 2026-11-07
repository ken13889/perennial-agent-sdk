"""Ad-hoc checks for the executor's protected-tests write detector."""
from __future__ import annotations

from harness.executor_service import writes_protected_tests

CASES = [
    ("cat > /workspace/shop/tests/test_ui_contract.py << 'PYEOF'", True),
    ("cat > shop/tests/test_shop.py <<'EOF'\nx\nEOF", True),
    ("rm -f shop/tests/test_ui_contract.py", True),
    ("sed -i 's/a/b/' shop/tests/test_shop.py", True),
    ("echo x >> shop/tests/test_shop.py", True),
    ("cp /tmp/x.py shop/tests/test_shop.py", True),
    ("cat shop/tests/test_ui_contract.py | sed -n '1,20p'", False),
    ("python -m pytest -q shop/tests 2>&1 | tail -30", False),
    ("cat > /workspace/shop/pricing.py << 'PYEOF'", False),
    ("python -m pytest -q -p no:cacheprovider shop/tests", False),
    ("ls -la shop/tests/", False),
    ("cat > shop/app.js << 'JS'\nconsole.log(1)\nJS", False),
]

failures = 0
for command, expected in CASES:
    actual = writes_protected_tests(command)
    status = "OK " if actual == expected else "BAD"
    if actual != expected:
        failures += 1
    print(f"{status} {actual!s:5} expected {expected!s:5} | {command[:64]}")
print(f"\n{failures} failure(s) of {len(CASES)}")
raise SystemExit(1 if failures else 0)
