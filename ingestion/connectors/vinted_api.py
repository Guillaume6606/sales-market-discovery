"""Vinted connector backed by the catalogue API and public item pages."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from time import monotonic
from typing import TYPE_CHECKING, Any

from curl_cffi.requests.exceptions import RequestException
from loguru import logger
from redis.asyncio import Redis

from ingestion.connectors.vinted_transport import ReliableVintedScraper, VintedHTTPError
from libs.common.condition import normalize_condition
from libs.common.cooldown import set_source_cooldown, source_cooldown_active
from libs.common.models import Listing
from libs.common.scraping import ScrapingUtils
from libs.common.settings import settings

if TYPE_CHECKING:
    from libs.common.models import ListingDetail


COOLDOWN_SECONDS = 300
_redis: Redis | None = None


def _get_redis() -> Redis:
    global _redis
    if _redis is None:
        _redis = Redis.from_url(settings.redis_url, socket_connect_timeout=2, socket_timeout=2)
    return _redis


class VintedAPIConnector:
    """Wrapper around ``ReliableVintedScraper`` that returns project ``Listing`` models.

    Access remains subject to Vinted protection.
    """

    BASE_URL = "https://www.vinted.fr"
    SOURCE = "vinted"
    _cooldown_until = 0.0

    def __init__(self) -> None:
        self._scraping_utils = ScrapingUtils()

    async def _cooldown_active(self) -> bool:
        if monotonic() < self._cooldown_until:
            return True
        try:
            return await source_cooldown_active(_get_redis(), self.SOURCE)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Vinted cooldown lookup failed: {}", type(exc).__name__)
            return False

    async def _start_cooldown(self) -> None:
        type(self)._cooldown_until = monotonic() + COOLDOWN_SECONDS
        try:
            await set_source_cooldown(_get_redis(), self.SOURCE, COOLDOWN_SECONDS)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Vinted cooldown persistence failed: {}", type(exc).__name__)

    @asynccontextmanager
    async def _session(self) -> AsyncIterator[ReliableVintedScraper]:
        if await self._cooldown_active():
            raise RuntimeError("Vinted cooldown after access denial or rate limit")
        config: dict[str, Any] = {"timeout": 30.0}
        if settings.scraping_proxy_url:
            config["proxy"] = settings.scraping_proxy_url
        async with ReliableVintedScraper(self.BASE_URL, config=config) as scraper:
            try:
                await scraper.refresh_cookie()
                yield scraper
            except VintedHTTPError as exc:
                if exc.status_code in {401, 403, 429}:
                    await self._start_cooldown()
                raise

    @staticmethod
    def _failure_reason(exc: Exception) -> str:
        if isinstance(exc, VintedHTTPError):
            return f"HTTP {exc.status_code}"
        if isinstance(exc, RequestException):
            return type(exc).__name__
        if isinstance(exc, RuntimeError) and str(exc).startswith("Vinted cooldown"):
            return "cooldown after access denial or rate limit"
        return type(exc).__name__

    async def search_items(self, keyword: str, limit: int = 50) -> list[Listing]:
        """Search Vinted via the REST API and return ``Listing`` objects.

        Parameters
        ----------
        keyword:
            Free-text search query.
        limit:
            Maximum number of results to return.
        """
        if limit <= 0:
            return []

        logger.info("Searching Vinted API for: {}", keyword)

        results: list[Listing] = []

        try:
            async with self._session() as scraper:
                params: dict[str, Any] = {
                    "search_text": keyword,
                    "per_page": min(limit, 96),
                    "order": "newest_first",
                }

                items = await scraper.search(params)

                for item in items:
                    listing = self._map_item_to_listing(item)
                    if listing:
                        results.append(listing)
                        if len(results) >= limit:
                            break

        except Exception as exc:
            reason = self._failure_reason(exc)
            logger.error("Vinted API search failed: {}", reason)
            raise RuntimeError(f"Vinted API search failed: {reason}") from None

        return results

    async def fetch_detail(self, listing_id: str, obs_id: int) -> ListingDetail | None:
        """Fetch description and photo for a single Vinted listing from its public page.

        Vinted items are always shipped (``local_pickup_only=False``) and
        offers are always enabled (``negotiation_enabled=True``). Posting date,
        seller age and counters are not exposed on the public page. Failures
        are logged and ``None`` is returned rather than raising.
        """
        from libs.common.models import ListingDetail

        try:
            async with self._session() as scraper:
                item = await scraper.item(listing_id)
        except Exception as exc:
            logger.warning("Vinted item fetch failed: {}", self._failure_reason(exc))
            return None

        if item is None:
            return None

        return ListingDetail(
            obs_id=obs_id,
            description=item["description"],
            photo_urls=item["photo_urls"],
            original_posted_at=None,
            seller_account_age_days=None,
            seller_transaction_count=None,
            view_count=None,
            favorite_count=None,
            local_pickup_only=False,  # Vinted is always shipped
            negotiation_enabled=True,  # Vinted always allows offers
        )

    def _map_item_to_listing(self, data: dict[str, Any]) -> Listing | None:
        """Map a raw Vinted API item dict to a project ``Listing``.

        Handles the various price representations returned by the API
        (dict with amount/currency_code, float, int, or str).
        """
        item_id = data.get("id")
        if not item_id:
            logger.debug("Skipping Vinted item without an id")
            return None

        title = data.get("title") or ""
        price_value, currency = self._extract_price(data)
        url = self._build_url(data.get("url"))

        if data.get("is_closed") or data.get("is_reserved"):
            return None

        item_box = data.get("item_box") or {}
        box_condition = str(item_box.get("second_line") or "").rsplit("·", 1)[-1].strip()
        condition_raw = data.get("status") or box_condition or None
        location = data.get("localization") or None
        brand = data.get("brand_title") or item_box.get("first_line") or None
        size = data.get("size_title") or None
        color = data.get("color1") or None

        return Listing(
            source=self.SOURCE,
            listing_id=str(item_id),
            title=self._scraping_utils.clean_text(title),
            price=price_value,
            currency=currency,
            condition_raw=condition_raw,
            condition_norm=normalize_condition(condition_raw or ""),
            location=location,
            seller_rating=None,
            shipping_cost=None,
            observed_at=datetime.now(UTC),
            is_sold=False,
            url=url,
            brand=brand,
            size=size,
            color=color,
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _extract_price(self, data: dict[str, Any]) -> tuple[float | None, str]:
        """Extract price and currency from various API representations."""
        raw_price = data.get("price")

        if isinstance(raw_price, dict):
            amount_str = raw_price.get("amount")
            currency = raw_price.get("currency_code") or "EUR"
            if amount_str is not None:
                try:
                    return float(amount_str), currency
                except (ValueError, TypeError):
                    return None, currency
            return None, currency

        if isinstance(raw_price, (int, float)):
            return float(raw_price), data.get("currency") or "EUR"

        if isinstance(raw_price, str):
            try:
                return float(raw_price), data.get("currency") or "EUR"
            except ValueError:
                parsed = self._scraping_utils.extract_price(raw_price)
                return parsed, data.get("currency") or "EUR"

        return None, data.get("currency") or "EUR"

    def _build_url(self, raw_url: str | None) -> str | None:
        """Prefix relative URLs with BASE_URL."""
        if not raw_url:
            return None
        if raw_url.startswith("http"):
            return raw_url
        return f"{self.BASE_URL}{raw_url}"


async def fetch_vinted_api_listings(keyword: str, limit: int = 50) -> list[Listing]:
    """Convenience function: search Vinted via the REST API."""
    connector = VintedAPIConnector()
    return await connector.search_items(keyword, limit=limit)
