"""Kiosk Shop development server (partial seed).

TODO: add POST /api/checkout, content types, safe static paths, and --self-test.
Run: python shop/server.py
"""
from __future__ import annotations

import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CATALOG = json.loads((ROOT / "data" / "products.json").read_text(encoding="utf-8"))


class Handler(BaseHTTPRequestHandler):
    server_version = "KioskShop/0.1"

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/api/products":
            self._json(200, CATALOG)
            return
        self._json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        self._json(501, {"error": "checkout is not implemented yet"})

    def _json(self, status: int, payload: object) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
