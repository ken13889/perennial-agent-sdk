"""Screenshots of the administration page with made-up data, for the README.

    python scripts/screenshot_admin.py                 # writes docs/images/admin-*.png
    python scripts/screenshot_admin.py --keep          # serve the fake page to try UI changes
    python scripts/screenshot_admin.py --out DIR --all # every tab, somewhere else

The real platform, service, API and web component run against a temporary folder and
database and a fake Claude CLI: no real account or key is read and no request leaves the
machine. Needs the claude-code and responses extras, and Chrome, Chromium or Edge.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

import uvicorn
from sqlalchemy import insert

from perennial_agent import DatabaseConfig, Perennial, SDKConfig, SecretBox
from perennial_agent import schema as s
from perennial_agent.admin_http import AdminApp
from perennial_agent.blobcrypt import Keyring
from perennial_agent.claude_service import ClaudeAccountsService
from perennial_agent.config import ClaudeCodeSettings

OUTPUT = Path(__file__).resolve().parents[1] / "docs" / "images"
WIDTH = 1100
# Tab and picture height; the first two are the README's.
TABS = {"accounts": 760, "usage": 660, "vendors": 560, "prices": 900, "budgets": 600}
HOUR, DAY = 3600, 86400
# `claude auth status`: whatever the account's folder says.
FAKE_CLI = """
import os, pathlib
print((pathlib.Path(os.environ["CLAUDE_CONFIG_DIR"]) / "auth.json").read_text())
"""


def _sign_in(account, email: str, plan: str, expires_in: float) -> None:
    account.config_dir.mkdir(parents=True, exist_ok=True)
    expires = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + expires_in))
    (account.config_dir / "auth.json").write_text(json.dumps({
        "loggedIn": True, "email": email, "orgId": account.id, "subscriptionType": plan,
        "loginExpiresAt": expires}), encoding="utf-8")


def _usage(account, window: str, used: float, resets_in: float, status: str = "allowed") -> None:
    account.record_usage({"rate_limit_type": window, "utilization": used, "status": status,
                          "resets_at": time.time() + resets_in})


def fake_service(root: Path) -> ClaudeAccountsService:
    script = root / "fake_cli.py"
    script.write_text(FAKE_CLI, encoding="utf-8")
    service = ClaudeAccountsService(ClaudeCodeSettings(config_dir=str(root / "accounts")),
                                    cli=[sys.executable, str(script)])
    accounts = service.accounts
    personal = accounts.update("default", label="Personal")
    work = accounts.add("Work")
    side = accounts.add("Side project")

    _sign_in(personal, "alex@example.com", "pro", 26 * DAY + 5 * HOUR)
    _usage(personal, "five_hour", 0.42, 2 * HOUR + 1200)
    _usage(personal, "seven_day", 0.61, 3 * DAY + 4 * HOUR)

    _sign_in(work, "alex@work.example.com", "max", 12 * DAY + 2 * HOUR)
    _usage(work, "five_hour", 1.0, HOUR + 2400, "rejected")
    _usage(work, "seven_day", 0.37, 5 * DAY)
    work.limit.block(time.time() + HOUR + 2400, 900)

    _sign_in(side, "alex@side.example.com", "pro", 18 * HOUR + 600)
    _usage(side, "five_hour", 0.08, 4 * HOUR)
    _usage(side, "seven_day", 0.93, DAY + 2 * HOUR)
    return service


async def fake_platform(platform: Perennial) -> None:
    vendors = platform.vendors
    await vendors.add("openai-work", base_url="https://api.openai.example/v1", api_style="responses")
    await vendors.add_key("openai-work", "team-a", "sk-made-up-000000000000-a1b2")
    await vendors.add_key("openai-work", "team-b", "sk-made-up-000000000000-c3d4")
    await vendors.set_model("openai-work", "large-model", context_window=200_000)
    await vendors.set_model("openai-work", "small-model", context_window=128_000)
    await vendors.add("local-vllm", base_url="http://vllm.internal:8000/v1")
    await vendors.set_model("local-vllm", "open-model", context_window=32_768)
    await platform.prices.add("openai-work", "large-model",
                              {"input": "2.50", "cache_read": "0.25", "output": "10"})
    await platform.prices.add("openai-work", "small-model", {"input": "0.15", "output": "0.60"})
    await platform.prices.add("openai-work", "large-model", {"input": "1.25"}, recurrence={
        "start": "22:00", "end": "06:00", "timezone": "Europe/Rome"})
    await platform.budgets.add(project="acme", limit="40", period="month")
    await platform.budgets.add(vendor="openai-work", key="team-a", limit="5", period="day")

    bucket = int(datetime.now(UTC).timestamp() // 900) * 900
    rows = [("acme.web", "large-model", "team-a", 4_200_000, 9_800_000, 610_000),
            ("acme.app", "large-model", "team-b", 1_100_000, 2_300_000, 190_000),
            ("acme.app", "small-model", "team-a", 7_400_000, 0, 880_000),
            ("internal", "open-model", "", 2_000_000, 0, 300_000)]

    def add(conn):
        for project, model, key, fresh, cached, output in rows:
            for kind, tokens in (("input", fresh), ("cache_read", cached), ("output", output)):
                if tokens:
                    conn.execute(insert(s.usage_totals).values(
                        bucket=bucket, project=project, model=model, key=key, service_tier="default",
                        vendor="local-vllm" if model == "open-model" else "openai-work",
                        prompt_band=0, token_type=kind, tokens=tokens))
    await platform._store.call(add)
    await platform.check_budgets()


def _browser() -> str:
    candidates = [os.environ.get("BROWSER_PATH"), shutil.which("chrome"), shutil.which("chromium"),
                  shutil.which("google-chrome"), shutil.which("msedge"),
                  r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                  r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                  "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    raise SystemExit("No Chrome, Chromium or Edge found; set BROWSER_PATH")


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--keep", action="store_true", help="serve the page instead of capturing it")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--out", type=Path, default=OUTPUT)
    parser.add_argument("--all", action="store_true", help="every tab, not only the README's")
    options = parser.parse_args()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        root = Path(folder)
        config = SDKConfig(database=DatabaseConfig(url="sqlite:///" + (root / "demo.db").as_posix(),
                                                   auto_migrate=True))
        box = SecretBox(Keyring({"demo": os.urandom(32)}, "demo"))
        async with Perennial(config, secrets=box, budget_check_seconds=3600) as platform:
            await fake_platform(platform)
            app = AdminApp(platform, fake_service(root))
            await serve(app, options, root)


async def serve(app: AdminApp, options: argparse.Namespace, root: Path) -> None:
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=options.port,
                                           log_level="warning"))
    serving = asyncio.create_task(server.serve())
    url = f"http://127.0.0.1:{options.port}/#token={app.token}"
    try:
        while not server.started:
            if serving.done():
                raise SystemExit("The server did not start; is the port in use?")
            await asyncio.sleep(0.05)
        assert app.accounts is not None
        await app.accounts.check()
        if options.keep:
            print(f"Open {url}", flush=True)
            await serving
            return
        options.out.mkdir(parents=True, exist_ok=True)
        for tab, height in list(TABS.items())[:None if options.all else 2]:
            picture = options.out.resolve() / f"admin-{tab}.png"
            browser = await asyncio.create_subprocess_exec(
                _browser(), "--headless=new", "--disable-gpu", "--hide-scrollbars",
                f"--user-data-dir={root / tab}", f"--window-size={WIDTH},{height}",
                "--force-device-scale-factor=1.5", "--virtual-time-budget=4000",
                f"--screenshot={picture}", f"{url}&tab={tab}",
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            async with asyncio.timeout(60):
                await browser.wait()
            print(f"Wrote {picture}")
    finally:
        server.should_exit = True
        await asyncio.gather(serving, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(main())
