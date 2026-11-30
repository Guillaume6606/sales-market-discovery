"""Bounded, browser-impersonating HTTP client for Vinted search and item pages.

Vinted serves search from ``/svc-catalogue/items`` on the ``api.`` host and
rejects clients without a browser TLS fingerprint, so requests go through
``curl_cffi``. Item details come from the public item page: the JSON item
endpoints are not reachable anonymously.
"""

import asyncio
import json
import re
from typing import Any, Self

from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import RequestException

_JSON_LD = re.compile(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', re.DOTALL)


class VintedHTTPError(RuntimeError):
    def __init__(self, status_code: int) -> None:
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code


class ReliableVintedScraper:
    RETRY_DELAY = 1.0
    SEARCH_PATH = "/svc-catalogue/items"
    SESSION_COOKIE = "access_token_web"

    def __init__(
        self,
        baseurl: str,
        *,
        config: dict[str, Any] | None = None,
        session: Any | None = None,
    ) -> None:
        config = config or {}
        self.baseurl = baseurl
        self.api_url = baseurl.replace("://www.", "://api.", 1)
        if session is None:
            proxy = config.get("proxy")
            session = AsyncSession(
                impersonate="chrome",
                timeout=config.get("timeout", 30.0),
                proxies={"http": proxy, "https": proxy} if proxy else None,
            )
        self._session = session

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self._session.close()

    async def _get(self, url: str, **kwargs: Any) -> Any:
        for attempt in range(3):
            try:
                response = await self._session.get(url, **kwargs)
            except RequestException:
                if attempt == 2:
                    raise
            else:
                if response.status_code < 400:
                    return response
                if response.status_code not in {500, 502, 503, 504} or attempt == 2:
                    raise VintedHTTPError(response.status_code)
            await asyncio.sleep(self.RETRY_DELAY * (2**attempt))
        raise RuntimeError("Vinted request exhausted retries")

    async def refresh_cookie(self) -> None:
        await self._get(f"{self.baseurl}/", headers={"Accept-Language": "fr-FR,fr;q=0.9"})
        if not self._session.cookies.get(self.SESSION_COOKIE):
            raise RuntimeError("Vinted bootstrap returned no session cookie")

    async def search(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        response = await self._get(
            f"{self.api_url}{self.SEARCH_PATH}",
            params=params,
            headers={"Accept": "application/json", "Accept-Language": "fr-FR,fr;q=0.9"},
        )
        return list(response.json().get("items") or [])

    async def item(self, listing_id: str) -> dict[str, Any] | None:
        response = await self._get(
            f"{self.baseurl}/items/{listing_id}",
            headers={"Accept-Language": "fr-FR,fr;q=0.9"},
        )
        for block in _JSON_LD.findall(response.text):
            try:
                data = json.loads(block)
            except ValueError:
                continue
            if isinstance(data, dict) and data.get("@type") == "Product":
                images = data.get("image") or []
                if isinstance(images, str):
                    images = [images]
                return {
                    "description": data.get("description") or None,
                    "photo_urls": [url for url in images if isinstance(url, str)],
                }
        return None
