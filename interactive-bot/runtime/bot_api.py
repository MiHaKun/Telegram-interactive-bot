"""Minimal Telegram Bot API HTTP transport.

The production runtime only needs JSON calls and one multipart upload (the
captcha image).  This module deliberately does not model Telegram objects: it
returns decoded ``result`` payloads and classifies transport/API failures into
a small exception hierarchy the poller can act on.

Two HTTPX clients are kept open for the process lifetime: a single-connection
long-polling pool and a bounded business pool.  Writes are never retried here;
retry policy belongs to the poller / caller.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Mapping
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import httpx

DEFAULT_BASE_URL = "https://api.telegram.org"
ALLOWED_UPDATES = ("message", "callback_query")


class BotAPIError(Exception):
    """Base class for all Telegram Bot API failures."""


class BadRequest(BotAPIError):
    """Telegram rejected the request (HTTP 400 / explicit ok:false 4xx)."""


class RateLimited(BotAPIError):
    """HTTP 429; ``retry_after`` is in seconds."""

    def __init__(self, retry_after: float):
        self.retry_after = float(retry_after)
        super().__init__(f"telegram rate limited; retry after {self.retry_after:g}s")


class Conflict(BotAPIError):
    """Another getUpdates consumer owns the bot token."""


class AuthError(BotAPIError):
    """Bot token is invalid or lacks permission."""


class TransientError(BotAPIError):
    """Network, timeout, malformed response or server-side 5xx."""


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def http_timeouts() -> dict[str, float]:
    """Timeouts shared with the legacy PTB entry for a like-for-like A/B."""
    return {
        "connect": float(_int_env("HTTP_CONNECT_TIMEOUT", 5)),
        "read": float(_int_env("HTTP_READ_TIMEOUT", 10)),
        "write": float(_int_env("HTTP_WRITE_TIMEOUT", 20)),
        "pool": float(_int_env("HTTP_POOL_TIMEOUT", 5)),
    }


class BotAPI:
    """Small async Telegram Bot API client with injectable HTTPX transport."""

    def __init__(
        self,
        token: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        transport: httpx.AsyncBaseTransport | httpx.BaseTransport | None = None,
        pool_size: int | None = None,
        poll_read_timeout: float = 35.0,
    ) -> None:
        if not token:
            raise ValueError("bot token is required")
        self._token = token
        self._base_url = base_url.rstrip("/")
        business_pool = int(pool_size if pool_size is not None else _int_env("HTTP_POOL_SIZE", 8))
        timeouts = http_timeouts()
        self._business = httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(
                connect=timeouts["connect"],
                read=timeouts["read"],
                write=timeouts["write"],
                pool=timeouts["pool"],
            ),
            limits=httpx.Limits(
                max_connections=max(1, business_pool),
                max_keepalive_connections=max(1, business_pool),
            ),
        )
        # getUpdates is a long poll; its read timeout must exceed the server
        # wait (25 s) with margin.  One connection is enough and avoids
        # accidental concurrent pollers.
        self._polling = httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(
                connect=timeouts["connect"],
                read=max(poll_read_timeout, 35.0),
                write=timeouts["write"],
                pool=timeouts["pool"],
            ),
            limits=httpx.Limits(max_connections=1, max_keepalive_connections=1),
        )

    async def close(self) -> None:
        await asyncio.gather(
            self._business.aclose(), self._polling.aclose(), return_exceptions=True
        )

    async def __aenter__(self) -> BotAPI:
        return self

    async def __aexit__(self, *exc_info) -> None:
        await self.close()

    async def call(
        self,
        method: str,
        payload: Mapping[str, object],
        *,
        upload: Path | None = None,
    ) -> object:
        """Call one Bot API method and return its decoded ``result`` field."""
        return await self._request(
            self._business, method, payload, upload=upload
        )

    async def get_updates(
        self,
        offset: int | None,
        *,
        timeout: int = 25,
        limit: int = 20,
    ) -> list[dict[str, object]]:
        """Long-poll for updates.  Offset is confirmed by Telegram when sent."""
        payload: dict[str, object] = {
            "timeout": int(timeout),
            "limit": int(limit),
            "allowed_updates": list(ALLOWED_UPDATES),
        }
        if offset is not None:
            payload["offset"] = int(offset)
        result = await self._request(self._polling, "getUpdates", payload)
        if not isinstance(result, list):
            raise TransientError("telegram getUpdates returned a non-list result")
        updates: list[dict[str, object]] = []
        for item in result:
            if not isinstance(item, Mapping):
                raise TransientError("telegram getUpdates returned a non-object update")
            updates.append(dict(item))
        return updates

    async def _request(
        self,
        client: httpx.AsyncClient,
        method: str,
        payload: Mapping[str, object],
        *,
        upload: Path | None = None,
    ) -> object:
        url = f"{self._base_url}/bot{self._token}/{method}"
        try:
            if upload is not None:
                response = await self._post_multipart(client, url, payload, upload)
            else:
                response = await client.post(url, json=_jsonable(payload))
        except httpx.TimeoutException:
            raise TransientError("telegram request timed out") from None
        except httpx.HTTPError:
            raise TransientError("telegram transport error") from None

        return self._decode(response)

    async def _post_multipart(
        self,
        client: httpx.AsyncClient,
        url: str,
        payload: Mapping[str, object],
        upload: Path,
    ) -> httpx.Response:
        data: dict[str, str] = {}
        files: dict[str, tuple[str, Any, str]] = {}
        with ExitStack() as stack:
            found_upload = False
            for key, value in payload.items():
                if isinstance(value, Path):
                    handle = stack.enter_context(value.open("rb"))
                    files[key] = (value.name, handle, "application/octet-stream")
                    found_upload = True
                elif isinstance(value, bytes):
                    files[key] = (upload.name, value, "application/octet-stream")
                    found_upload = True
                elif isinstance(value, Mapping) or isinstance(value, (list, tuple)):
                    data[key] = json.dumps(value, ensure_ascii=False)
                elif isinstance(value, bool):
                    data[key] = "true" if value else "false"
                elif value is not None:
                    data[key] = str(value)
            if not found_upload:
                handle = stack.enter_context(upload.open("rb"))
                files["photo"] = (upload.name, handle, "application/octet-stream")
            return await client.post(url, data=data, files=files)

    @staticmethod
    def _decode(response: httpx.Response) -> object:
        status = response.status_code
        try:
            data = response.json()
        except ValueError:
            if status >= 500:
                raise TransientError(f"telegram returned HTTP {status}") from None
            raise BotAPIError(f"telegram returned a non-JSON response (HTTP {status})") from None

        if not isinstance(data, dict) or "ok" not in data or not isinstance(data["ok"], bool):
            if status >= 500:
                raise TransientError(f"telegram returned HTTP {status}")
            raise BotAPIError("telegram returned a malformed response")

        if data["ok"] is False:
            code = data.get("error_code", status)
            description = data.get("description") or "telegram api error"
            # Upstream proxies can answer 5xx with a JSON body of their own
            # (``{"ok": false, "error_code": 502, "description": "Bad Gateway"}``).
            # Any 5xx is a server-side failure and must stay retryable, never a
            # terminal BotAPIError.
            if status >= 500 or (isinstance(code, int) and code >= 500):
                raise TransientError(str(description))
            if code == 429:
                parameters = data.get("parameters")
                retry_after = 1.0
                if isinstance(parameters, Mapping):
                    try:
                        retry_after = float(parameters.get("retry_after", 1.0))
                    except (TypeError, ValueError):
                        retry_after = 1.0
                raise RateLimited(retry_after)
            if code == 409:
                raise Conflict("telegram getUpdates conflict")
            if code in (401, 403):
                raise AuthError("telegram rejected bot credentials")
            if isinstance(code, int) and 400 <= code < 500:
                raise BadRequest(str(description))
            raise BotAPIError(str(description))

        if status >= 500:
            raise TransientError(f"telegram returned HTTP {status}")
        return data.get("result")


def _jsonable(value: object) -> object:
    """Turn payload values into JSON-safe primitives without leaking file handles."""
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, bytes):
        raise BotAPIError("binary payload requires the upload argument")
    return value
