"""Screenshot of the Claude accounts page with made-up accounts, for the README.

    python scripts/screenshot_claude_accounts.py            # writes docs/images/claude-accounts.png
    python scripts/screenshot_claude_accounts.py --keep     # serve the fake page to try UI changes

The real service, API and web component run against a temporary folder and a fake CLI:
no real account is read and no request leaves the machine. Needs the claude-code and
responses extras, and Chrome, Chromium or Edge for the picture.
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
from pathlib import Path

import uvicorn

from perennial_agent.claude_http import ClaudeAccountsApp
from perennial_agent.claude_service import ClaudeAccountsService
from perennial_agent.config import ClaudeCodeSettings

OUTPUT = Path(__file__).resolve().parents[1] / "docs" / "images" / "claude-accounts.png"
WIDTH, HEIGHT = 1040, 690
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
    options = parser.parse_args()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        root = Path(folder)
        app = ClaudeAccountsApp(fake_service(root))
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=options.port,
                                               log_level="warning"))
        serving = asyncio.create_task(server.serve())
        url = f"http://127.0.0.1:{options.port}/#token={app.token}"
        try:
            while not server.started:
                if serving.done():
                    raise SystemExit("The server did not start; is the port in use?")
                await asyncio.sleep(0.05)
            await app.service.check()
            if options.keep:
                print(f"Open {url}", flush=True)
                await serving
                return
            OUTPUT.parent.mkdir(parents=True, exist_ok=True)
            browser = await asyncio.create_subprocess_exec(
                _browser(), "--headless=new", "--disable-gpu", "--hide-scrollbars",
                f"--user-data-dir={root / 'browser'}", f"--window-size={WIDTH},{HEIGHT}",
                "--force-device-scale-factor=1.5", "--virtual-time-budget=4000",
                f"--screenshot={OUTPUT}", url,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            async with asyncio.timeout(60):
                await browser.wait()
            print(f"Wrote {OUTPUT}")
        finally:
            server.should_exit = True
            await asyncio.gather(serving, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(main())
