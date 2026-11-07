"""Token counting backed by the actual inference server.

The SDK's default `ConservativeTokenCounter` measures serialized UTF-8 **bytes**.
That is deliberately pessimistic, but it makes a configured window meaningless: a
`context_window` of 65536 compacts at roughly 16k real tokens, i.e. an eighth of what
MiniCPM5-2B can actually hold. In the lab this caused 135 compactions in one run.

This counter asks llama-server to render the conversation with its own chat template
(`/apply-template`) and then tokenize it (`/tokenize`). The result is the exact count
the server will use, including the tool schemas and the template framing.

It is a lab-only helper, not part of the SDK package.
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
from collections import OrderedDict
from typing import Any

import httpx

log = logging.getLogger("lab.token_counter")


class ServerTokenCounter:
    """Exact token counts from the inference server's chat template and tokenizer.

    Parameters
    ----------
    base_url:
        Chat server root, e.g. ``http://127.0.0.1:8080``.
    cache_size:
        Number of rendered+tokenized prompts to memoize. Counting happens once per
        model turn, so a small cache removes almost all repeat work.
    fallback_bytes_per_token:
        Only used when the server is unreachable. Bytes are the SDK default and are
        conservative, so the run degrades but never under-counts the real window.
    """

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 30.0,
        cache_size: int = 64,
        fallback_bytes_per_token: float = 4.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.client = httpx.Client(
            base_url=self.base_url,
            timeout=httpx.Timeout(timeout, connect=5),
            limits=httpx.Limits(max_connections=2, max_keepalive_connections=2),
        )
        self.cache_size = cache_size
        self.fallback_bytes_per_token = fallback_bytes_per_token
        self._cache: OrderedDict[str, int] = OrderedDict()
        self._lock = threading.Lock()
        self._server_ok: bool | None = None

    def close(self) -> None:
        self.client.close()

    # -- internals ---------------------------------------------------------
    def _key(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None) -> str:
        payload = json.dumps({"messages": messages, "tools": tools or []}, sort_keys=True, default=str)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def _render(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None) -> str | None:
        body: dict[str, Any] = {"messages": messages}
        if tools:
            body["tools"] = tools
        try:
            response = self.client.post("/apply-template", json=body)
            if response.status_code >= 400:
                return None
            prompt = response.json().get("prompt")
            return prompt if isinstance(prompt, str) else None
        except (httpx.HTTPError, ValueError):
            return None

    def _tokenize(self, content: str) -> int | None:
        try:
            response = self.client.post("/tokenize", json={"content": content})
            if response.status_code >= 400:
                return None
            tokens = response.json().get("tokens")
            return len(tokens) if isinstance(tokens, list) else None
        except (httpx.HTTPError, ValueError):
            return None

    def _estimate(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None) -> int:
        payload = json.dumps({"messages": messages, "tools": tools or []}, ensure_ascii=False)
        return int(len(payload.encode("utf-8")) / self.fallback_bytes_per_token) + 32

    # -- public API (matches TokenCounter) ---------------------------------
    def count(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None) -> int:
        key = self._key(messages, tools)
        with self._lock:
            if key in self._cache:
                self._cache.move_to_end(key)
                return self._cache[key]

        rendered = self._render(messages, tools)
        value = self._tokenize(rendered) if rendered is not None else None
        if value is None:
            if self._server_ok is not False:
                log.warning("tokenizer_unavailable falling back to a byte estimate")
            self._server_ok = False
            return self._estimate(messages, tools)

        if self._server_ok is not True:
            log.info("tokenizer_ready source=%s/apply-template+/tokenize", self.base_url)
        self._server_ok = True
        with self._lock:
            self._cache[key] = value
            while len(self._cache) > self.cache_size:
                self._cache.popitem(last=False)
        return value
