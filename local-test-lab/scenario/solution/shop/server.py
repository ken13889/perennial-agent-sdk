"""Kiosk Shop development server (zero dependencies).

Serves the static storefront and a small JSON API. Run:
    python shop/server.py
    python shop/server.py --self-test
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

ROOT = Path(__file__).resolve().parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from shop.pricing import PricingError, calculate_cart, checkout  # noqa: E402

CATALOG_RAW = json.loads((ROOT / "data" / "products.json").read_text(encoding="utf-8"))
CATALOG = {row["id"]: row for row in CATALOG_RAW}
STATIC_FILES = {"index.html", "app.js", "styles.css", "favicon.svg"}
MAX_BODY_BYTES = 256 * 1024


def _content_type(path: Path) -> str:
    guessed, _ = mimetypes.guess_type(path.name)
    if guessed:
        return guessed
    if path.suffix == ".js":
        return "text/javascript; charset=utf-8"
    if path.suffix == ".css":
        return "text/css; charset=utf-8"
    return "application/octet-stream"


class Handler(BaseHTTPRequestHandler):
    server_version = "KioskShop/1.0"

    def do_GET(self) -> None:  # noqa: N802
        path = unquote(urlparse(self.path).path)
        if path == "/api/products":
            self._json(200, CATALOG_RAW)
            return
        if path == "/api/health":
            self._json(200, {"status": "ok", "products": len(CATALOG_RAW)})
            return
        if path.startswith("/api/"):
            self._json(404, {"error": "not found"})
            return
        name = "index.html" if path in {"", "/"} else path.lstrip("/")
        if name not in STATIC_FILES:
            self._json(404, {"error": "not found"})
            return
        candidate = (ROOT / name).resolve()
        if candidate.parent != ROOT or not candidate.is_file():
            self._json(404, {"error": "not found"})
            return
        body = candidate.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", _content_type(candidate))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path != "/api/checkout":
            self._json(404, {"error": "not found"})
            return
        length = self.headers.get("Content-Length")
        try:
            size = int(length or "0")
        except ValueError:
            self._json(400, {"error": "invalid content length"})
            return
        if size <= 0 or size > MAX_BODY_BYTES:
            self._json(400, {"error": "request body is missing or too large"})
            return
        try:
            payload: Any = json.loads(self.rfile.read(size).decode("utf-8"))
            order = checkout(payload, CATALOG)
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._json(400, {"error": "request body must be valid JSON"})
            return
        except (PricingError, ValueError) as exc:
            self._json(400, {"error": str(exc)})
            return
        self._json(200, order)

    def _json(self, status: int, payload: object) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args: object) -> None:
        sys.stderr.write("kiosk-shop: " + (fmt % args) + "\n")


def self_test() -> int:
    sample = [{"product_id": "p-001", "quantity": 2}, {"product_id": "p-005", "quantity": 2}]
    cart = calculate_cart(sample, CATALOG, code="SAVE10")
    order = checkout(
        {
            "items": sample,
            "code": "SAVE10",
            "customer": {"name": "Lab Tester", "email": "lab@example.com", "address": "1 Test Street"},
        },
        CATALOG,
    )
    checks = {
        "catalog_size": len(CATALOG) == len(CATALOG_RAW) and len(CATALOG) >= 20,
        "line_count": len(cart["lines"]) == 2,
        "discount_applied": cart["discount"] > 0,
        "tax_applied": cart["tax"] > 0,
        "shipping_rule": cart["shipping"] == 0 or cart["discounted_subtotal"] < 75,
        "total_consistent": cart["total"] == round(cart["discounted_subtotal"] + cart["shipping"] + cart["tax"], 2),
        "order_id": order["order_id"].startswith("KIOSK-"),
        "customer_normalized": order["customer"]["email"] == "lab@example.com",
    }
    report = {"ok": all(checks.values()), "checks": checks, "cart": cart, "order_id": order["order_id"]}
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Kiosk Shop development server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--self-test", action="store_true", help="run offline checks and exit")
    args = parser.parse_args()
    if args.self_test:
        return self_test()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Kiosk Shop listening on http://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
