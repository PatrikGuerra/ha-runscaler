"""HTTPS transport for management v2."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import aiohttp

from homeassistant.exceptions import ConfigEntryAuthFailed

from .const import HEALTH_TIMEOUT


class APIError(Exception):
    """Keep request credentials, private URLs and response bodies out of errors."""

    def __init__(self, status: int = 0, retry_after: str | None = None) -> None:
        self.status = status
        self.delay = 0
        if retry_after:
            try:
                self.delay = max(0, int(retry_after))
            except ValueError:
                try:
                    deadline = parsedate_to_datetime(retry_after)
                    self.delay = max(0, int((deadline - datetime.now(timezone.utc)).total_seconds()) + 1)
                except (ValueError, TypeError, OverflowError):
                    pass
        super().__init__(f"Management request failed ({status})")


class ManagerClient:
    def __init__(self, session: aiohttp.ClientSession, url: str, token: str) -> None:
        try:
            parsed = urlsplit(url)
            if (
                parsed.scheme != "https" or not parsed.hostname or parsed.port == 0
                or parsed.username is not None or parsed.query or parsed.fragment
                or parsed.path not in ("", "/") or any(c.isspace() for c in url)
                or not token or not token.isascii() or not token.isprintable()
                or any(c.isspace() for c in token)
            ):
                raise ValueError
        except ValueError:
            raise APIError() from None
        self._session = session
        self._base = url.rstrip("/") + "/api/v2/"
        self._token = token

    async def request(
        self, resource: str, *, method: str = "GET", payload: dict | None = None,
        key: str | None = None, revision: str | None = None,
    ) -> tuple[dict[str, Any], str | None]:
        headers = {"Authorization": f"Bearer {self._token}"}
        if key:
            headers["Idempotency-Key"] = key
        if revision:
            headers["If-Match"] = revision
        try:
            async with asyncio.timeout(HEALTH_TIMEOUT if method == "GET" else 130):
                async with self._session.request(
                    method, self._base + resource, headers=headers, json=payload,
                    allow_redirects=False, ssl=True,
                ) as response:
                    if response.status == 401:
                        raise ConfigEntryAuthFailed("Management credential expired or revoked")
                    if response.status != (200 if method == "GET" else 202):
                        raise APIError(response.status, response.headers.get("Retry-After"))
                    body = bytearray()
                    async for part in response.content.iter_chunked(16384):
                        if len(body) + len(part) > 1024 * 1024:
                            raise APIError()
                        body.extend(part)
                    data = json.loads(body)
                    if not isinstance(data, dict):
                        raise APIError()
                    return data, response.headers.get("ETag")
        except (aiohttp.ClientError, TimeoutError, ValueError):
            raise APIError() from None

    async def capabilities(self) -> dict[str, Any]:
        data, _ = await self.request("capabilities")
        try:
            UUID(data["manager_id"])
            if data["api_version"] != "v2" or any(
                not isinstance(data[key], list) or not all(isinstance(v, str) for v in data[key])
                for key in ("actions", "fields", "groups")
            ):
                raise ValueError
        except (ValueError, KeyError, AttributeError, TypeError):
            raise APIError() from None
        return data
