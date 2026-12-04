"""LeBonCoin connector backed by the public lbc package."""

from __future__ import annotations

import asyncio
import re
import secrets
from collections.abc import Iterable
from datetime import UTC, datetime
from time import monotonic
from typing import TYPE_CHECKING, Any

import lbc
from lbc.exceptions import DatadomeError, RequestError
from loguru import logger
from redis.asyncio import Redis

from libs.common.condition import normalize_condition
from libs.common.cooldown import set_source_cooldown, source_cooldown_active
from libs.common.models import Listing
from libs.common.scraping import ScrapingUtils
from libs.common.settings import settings

if TYPE_CHECKING:
    from libs.common.models import ListingDetail


COOLDOWN_SECONDS = 300
PROXY_DENIAL_RETRIES = 2
_redis: Redis | None = None


def _get_redis() -> Redis:
    global _redis
    if _redis is None:
        _redis = Redis.from_url(settings.redis_url, socket_connect_timeout=2, socket_timeout=2)
    return _redis


def _denial_status(exc: Exception) -> int | None:
    if isinstance(exc, DatadomeError):
        return 403
    if isinstance(exc, RequestError):
        match = re.fullmatch(r"Request failed with status code (401|403|429)\.", str(exc))
        if match:
            return int(match.group(1))
    return None


def _proxy_from_settings() -> lbc.Proxy | None:
    """Build an ``lbc.Proxy`` from ``SCRAPING_PROXY_URL`` if configured.

    With ``SCRAPING_PROXY_SESSION_SUFFIX`` each call gets its own proxy session,
    so one client keeps one exit IP and a rebuilt client gets a new one.
    """
    url = settings.scraping_proxy_url
    if not url:
        return None
    from urllib.parse import unquote, urlsplit

    parts = urlsplit(url)
    if not parts.hostname or not parts.port:
        logger.warning("SCRAPING_PROXY_URL is set but missing host or port — ignoring")
        return None
    suffix = settings.scraping_proxy_session_suffix.replace("{session}", secrets.token_hex(4))
    return lbc.Proxy(
        host=parts.hostname,
        port=parts.port,
        username=unquote(parts.username) if parts.username else None,
        password=unquote(parts.password) + suffix if parts.password else None,
        scheme=parts.scheme or "http",
    )


class LeBonCoinAPIConnector:
    """Wrapper around ``lbc.Client`` that returns project ``Listing`` models."""

    MAX_PAGE_SIZE = 35
    MAX_PAGES = 10
    SOURCE = "leboncoin"
    DETAIL_SOURCE = "leboncoin_detail"
    _cooldown_until = 0.0
    _detail_cooldown_until = 0.0

    def __init__(
        self,
        *,
        client: lbc.Client | None = None,
        proxy: lbc.Proxy | None = None,
    ) -> None:
        # Allow dependency injection for easier testing while still supporting proxy configuration.
        self._proxy: lbc.Proxy | None = None
        self._proxy_from_settings = client is None and proxy is None
        if client is not None:
            self._client = client
        else:
            self._proxy = proxy if proxy is not None else _proxy_from_settings()
            self._client = lbc.Client(proxy=self._proxy, max_retries=0)

        self._scraping_utils = ScrapingUtils()

    @classmethod
    async def _cooldown_active(cls, *, detail: bool = False) -> bool:
        """Search cooldown pauses everything; the detail cooldown pauses detail fetches only."""
        if monotonic() < cls._cooldown_until:
            return True
        if detail and monotonic() < cls._detail_cooldown_until:
            return True
        try:
            if await source_cooldown_active(_get_redis(), cls.SOURCE):
                return True
            return detail and await source_cooldown_active(_get_redis(), cls.DETAIL_SOURCE)
        except Exception as exc:  # noqa: BLE001
            logger.warning("LeBonCoin cooldown lookup failed: {}", type(exc).__name__)
            return False

    @classmethod
    async def _start_cooldown(cls, *, detail: bool = False) -> None:
        if detail:
            cls._detail_cooldown_until = monotonic() + COOLDOWN_SECONDS
        else:
            cls._cooldown_until = monotonic() + COOLDOWN_SECONDS
        try:
            await set_source_cooldown(
                _get_redis(), cls.DETAIL_SOURCE if detail else cls.SOURCE, COOLDOWN_SECONDS
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("LeBonCoin cooldown persistence failed: {}", type(exc).__name__)

    async def search_items(
        self,
        *,
        keyword: str | None = None,
        limit: int = 50,
        url: str | None = None,
        locations: Iterable[lbc.City | lbc.Department | lbc.Region] | None = None,
        sort: lbc.Sort = lbc.Sort.NEWEST,
        ad_type: lbc.AdType = lbc.AdType.OFFER,
        owner_type: lbc.OwnerType = lbc.OwnerType.ALL,
        extra_filters: dict[str, Any] | None = None,
    ) -> list[Listing]:
        """Search active listings by delegating to ``lbc.Client.search``.

        Parameters mirror ``lbc.Client.search``. Either ``keyword`` or ``url`` must be provided.
        ``extra_filters`` lets callers forward less-common arguments (e.g., price ranges).
        """

        if limit <= 0:
            return []

        if not keyword and not url:
            raise ValueError("Either keyword or url must be provided")

        if await self._cooldown_active():
            raise RuntimeError("LeBonCoin cooldown after access denial or rate limit")

        per_page = min(max(limit, 1), self.MAX_PAGE_SIZE)
        remaining = limit
        page = 1
        results: list[Listing] = []

        filters: dict[str, Any] = {
            "page": page,
            "limit": per_page,
            "sort": sort,
            "ad_type": ad_type,
            "owner_type": owner_type,
        }

        if keyword:
            filters["text"] = keyword
        if url:
            filters["url"] = url
        if locations:
            filters["locations"] = list(locations)
        if extra_filters:
            for key, value in extra_filters.items():
                if key in {"limit", "page"}:
                    continue
                filters[key] = value

        while remaining > 0 and page <= self.MAX_PAGES:
            filters["page"] = page

            try:
                raw_response = await self._call("search", **filters)
            except Exception as exc:
                denied_status = _denial_status(exc)
                if denied_status is not None:
                    await self._start_cooldown()
                reason = f"HTTP {denied_status}" if denied_status else type(exc).__name__
                logger.error("LeBonCoin API search failed (page={}): {}", page, reason)
                raise RuntimeError(f"LeBonCoin search failed: {reason}") from None

            ads = list(getattr(raw_response, "ads", []) or [])
            if not ads:
                break

            mapped = 0
            for ad in ads:
                listing = self._map_ad_to_listing(ad)
                if listing:
                    results.append(listing)
                    mapped += 1
                    remaining -= 1
                    if remaining == 0:
                        break

            if len(ads) < per_page or mapped == 0:
                break

            page += 1

        return results

    async def _call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        """Call the SDK; a denial behind a rotating proxy is retried on a new session."""
        retries = PROXY_DENIAL_RETRIES if self._proxy is not None else 0
        for attempt in range(retries + 1):
            try:
                return await asyncio.to_thread(getattr(self._client, method), *args, **kwargs)
            except Exception as exc:
                if _denial_status(exc) is None or attempt == retries:
                    raise
                logger.warning("LeBonCoin denial, retrying on a fresh proxy session")
                if self._proxy_from_settings:
                    self._proxy = _proxy_from_settings()
                self._client = await asyncio.to_thread(lbc.Client, proxy=self._proxy, max_retries=0)
        raise RuntimeError("LeBonCoin request exhausted retries")

    def _map_ad_to_listing(self, ad: Any) -> Listing | None:
        ad_data = self._ad_to_dict(ad)
        listing_id = self._extract_listing_id(ad, ad_data)
        if not listing_id:
            logger.debug("Skipping ad without an identifier")
            return None

        title = self._extract_field(ad, ad_data, ["subject", "title", "name"]) or ""
        price_value, currency = self._extract_price(ad, ad_data)

        self._extract_field(
            ad, ad_data, ["body", "description", "content"]
        )  # reserved for future use
        condition_raw = self._extract_condition(ad, ad_data)
        location = self._extract_location(ad_data)
        shipping_cost = self._extract_shipping_cost(ad_data)
        url = self._extract_field(ad, ad_data, ["url", "permalink", "short_url"])

        return Listing(
            source=self.SOURCE,
            listing_id=str(listing_id),
            title=self._scraping_utils.clean_text(title),
            price=price_value,
            currency=currency or "EUR",
            condition_raw=condition_raw,
            condition_norm=normalize_condition(condition_raw or ""),
            location=location,
            seller_rating=None,
            shipping_cost=shipping_cost,
            observed_at=datetime.now(UTC),
            is_sold=False,
            url=url,
            brand=None,
            size=None,
            color=None,
        )

    async def fetch_detail(self, listing_id: str, obs_id: int) -> ListingDetail | None:
        """Fetch detailed data for a single LeBonCoin listing.

        Uses ``lbc.Client.get_ad()`` to retrieve the full ad object, then maps
        available fields to ``ListingDetail``.  LeBonCoin does not reliably
        expose seller account age or transaction count, so those fields are
        omitted.  View count is not available via the public API.

        Args:
            listing_id: The LeBonCoin ad ID (numeric string found in the URL).
            obs_id: The observation ID to associate with the detail record.

        Returns:
            A populated ``ListingDetail`` or ``None`` if the fetch fails.
        """
        from libs.common.models import ListingDetail

        if await self._cooldown_active(detail=True):
            return None
        try:
            ad = await self._call("get_ad", listing_id)
        except Exception as exc:
            if _denial_status(exc) is not None:
                await self._start_cooldown(detail=True)
            logger.warning("LeBonCoin detail fetch failed: {}", type(exc).__name__)
            return None

        if ad is None:
            return None

        description: str | None = getattr(ad, "body", None) or None

        # images is List[str] of large-format URLs
        raw_images = getattr(ad, "images", None) or []
        photo_urls: list[str] = [u for u in raw_images if isinstance(u, str)]

        # original_posted_at — first_publication_date is an ISO string
        original_posted_at = None
        raw_date = getattr(ad, "first_publication_date", None)
        if raw_date:
            try:
                original_posted_at = datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
            except (ValueError, AttributeError):
                pass

        # favorite_count — available on the detailed Ad object
        favorites = getattr(ad, "favorites", None)
        favorite_count = int(favorites) if favorites is not None else None

        # Seller account age — requires a separate user fetch; lazy-load via ad.user
        seller_account_age_days: int | None = None
        seller_transaction_count: int | None = None
        try:
            user = (
                None
                if await self._cooldown_active(detail=True)
                else await asyncio.to_thread(getattr, ad, "user")
            )
            registered_at_str = getattr(user, "registered_at", None)
            if registered_at_str:
                reg_dt = datetime.fromisoformat(registered_at_str.replace("Z", "+00:00"))
                seller_account_age_days = (datetime.now(UTC) - reg_dt).days
        except Exception as exc:
            if _denial_status(exc) is not None:
                await self._start_cooldown(detail=True)
            logger.debug("LeBonCoin user profile fetch failed: {}", type(exc).__name__)

        # LBC does not expose negotiation/pickup flags in the public API
        return ListingDetail(
            obs_id=obs_id,
            description=description,
            photo_urls=photo_urls,
            original_posted_at=original_posted_at,
            favorite_count=favorite_count,
            seller_account_age_days=seller_account_age_days,
            seller_transaction_count=seller_transaction_count,
            local_pickup_only=None,
            negotiation_enabled=None,
            view_count=None,
        )

    @staticmethod
    def _ad_to_dict(ad: Any) -> dict[str, Any]:
        if isinstance(ad, dict):
            return ad

        for attr_name in ("model_dump", "dict"):
            attr = getattr(ad, attr_name, None)
            if callable(attr):
                try:
                    return attr()
                except TypeError:
                    try:
                        return attr(exclude_none=True)
                    except TypeError:
                        continue

        if hasattr(ad, "__dict__") and isinstance(ad.__dict__, dict):
            return dict(ad.__dict__)

        return {}

    # LeBonCoin exposes condition inside the ad's `attributes` list
    # (Attribute(key="item_condition", value=<slug>, value_label=<French label>)),
    # never as a top-level field. The value_label ("Neuf", "Très bon état", …)
    # is the reliable human string that normalize_condition() understands.
    _CONDITION_KEYS = frozenset({"item_condition", "condition", "etat", "state"})

    def _extract_condition(self, ad: Any, ad_data: dict[str, Any]) -> str | None:
        attributes = ad_data.get("attributes")
        if attributes is None:
            attributes = getattr(ad, "attributes", None)
        for attr in attributes or []:
            attr_data = attr if isinstance(attr, dict) else self._ad_to_dict(attr)
            key = attr_data.get("key")
            if key and str(key).lower() in self._CONDITION_KEYS:
                value = attr_data.get("value_label") or attr_data.get("value")
                if value not in (None, ""):
                    return str(value)
        # Fall back to a top-level field in case a future API shape provides one.
        return self._extract_field(ad, ad_data, ["condition", "item_condition", "state"]) or None

    @staticmethod
    def _extract_field(ad: Any, ad_data: dict[str, Any], keys: Iterable[str]) -> Any | None:
        for key in keys:
            if key in ad_data and ad_data[key] not in (None, ""):
                return ad_data[key]
            if hasattr(ad, key):
                value = getattr(ad, key)
                if value not in (None, ""):
                    return value
        return None

    def _extract_price(self, ad: Any, ad_data: dict[str, Any]) -> tuple[float | None, str | None]:
        currency = ad_data.get("currency") or ad_data.get("price_currency") or "EUR"
        price_info = ad_data.get("price")

        if isinstance(price_info, dict):
            for key in ("amount", "value", "price", "raw"):
                if key in price_info and price_info[key] not in (None, ""):
                    value = price_info[key]
                    if isinstance(value, (int, float)):
                        return float(value), price_info.get("currency") or currency
                    if isinstance(value, str):
                        parsed = self._scraping_utils.extract_price(value)
                        if parsed is not None:
                            return parsed, price_info.get("currency") or currency

        if isinstance(price_info, (int, float)):
            return float(price_info), currency

        if isinstance(price_info, str):
            parsed = self._scraping_utils.extract_price(price_info)
            if parsed is not None:
                return parsed, currency

        # Fallback to attribute access if not already covered.
        attr_price = self._extract_field(ad, ad_data, ["price_value", "price_amount"])
        if isinstance(attr_price, (int, float)):
            return float(attr_price), currency

        if isinstance(attr_price, str):
            parsed = self._scraping_utils.extract_price(attr_price)
            if parsed is not None:
                return parsed, currency

        return None, currency

    def _extract_location(self, ad_data: dict[str, Any]) -> str | None:
        location_info = ad_data.get("location")
        if isinstance(location_info, dict):
            parts = [
                location_info.get("city"),
                location_info.get("zipcode") or location_info.get("postal_code"),
            ]
            location = " ".join(filter(None, parts)).strip()
            if location:
                return self._scraping_utils.clean_text(location)

        city = ad_data.get("city") or ad_data.get("location_label")
        if isinstance(city, str) and city.strip():
            return self._scraping_utils.clean_text(city)

        return None

    def _extract_shipping_cost(self, ad_data: dict[str, Any]) -> float | None:
        shipping_info = ad_data.get("shipping") or ad_data.get("delivery")
        if isinstance(shipping_info, dict):
            for key in ("price", "amount", "value"):
                if key in shipping_info and shipping_info[key] not in (None, ""):
                    value = shipping_info[key]
                    if isinstance(value, (int, float)):
                        return float(value)
                    if isinstance(value, str):
                        parsed = self._scraping_utils.extract_price(value)
                        if parsed is not None:
                            return parsed

        return None

    @staticmethod
    def _extract_listing_id(ad: Any, ad_data: dict[str, Any]) -> str | None:
        for key in ("list_id", "id", "ad_id", "document_id", "slug"):
            value = ad_data.get(key)
            if value:
                return str(value)
            if hasattr(ad, key):
                value = getattr(ad, key)
                if value:
                    return str(value)

        url = ad_data.get("url")
        if isinstance(url, str) and url:
            return url.rsplit("/", 1)[-1]

        return None


async def fetch_leboncoin_api_listings(
    keyword: str,
    limit: int = 50,
    **search_kwargs: Any,
) -> list[Listing]:
    if await LeBonCoinAPIConnector._cooldown_active():
        raise RuntimeError("LeBonCoin cooldown after access denial or rate limit")
    connector = await asyncio.to_thread(LeBonCoinAPIConnector)
    url = search_kwargs.pop("url", None)
    locations = search_kwargs.pop("locations", None)
    sort = search_kwargs.pop("sort", lbc.Sort.NEWEST)
    ad_type = search_kwargs.pop("ad_type", lbc.AdType.OFFER)
    owner_type = search_kwargs.pop("owner_type", lbc.OwnerType.ALL)

    return await connector.search_items(
        keyword=keyword,
        url=url,
        limit=limit,
        locations=locations,
        sort=sort,
        ad_type=ad_type,
        owner_type=owner_type,
        extra_filters=search_kwargs,
    )


async def fetch_leboncoin_api_sold(keyword: str, limit: int = 50) -> list[Listing]:
    logger.warning("LeBonCoin has no verified sold feed; sold ingestion is disabled.")
    return []


def parse_leboncoin_api_ads(ads: Iterable[Any]) -> list[Listing]:
    connector = LeBonCoinAPIConnector()
    return [listing for ad in ads if (listing := connector._map_ad_to_listing(ad))]
