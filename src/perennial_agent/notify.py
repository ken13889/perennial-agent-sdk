"""Sending a notification to the host: its callback, a webhook, or both."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

import httpx

from .types import JSON

logger = logging.getLogger("perennial_agent")
DELIVERY_TIMEOUT = 30.0
# A delivery that was claimed and not confirmed is tried again after this long.
DELIVERY_RETRY = 300.0

Notify = Callable[[JSON], Awaitable[None]]


async def send_notice(notice: JSON, on_notification: Notify | None,
                      webhook_url: str | None) -> bool:
    """Whether every configured receiver took it."""
    try:
        async with asyncio.timeout(DELIVERY_TIMEOUT):
            if on_notification is not None:
                await on_notification(notice)
            if webhook_url is not None:
                async with httpx.AsyncClient() as client:
                    (await client.post(webhook_url, json=notice)).raise_for_status()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("notification_delivery_failed", extra={"error_type": type(exc).__name__})
        return False
    return True
