"""Regression tests for connector reliability fixes (eBay rating, LBC paging, Vinted condition)."""

import re
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from bs4 import BeautifulSoup

from ingestion.connectors.ebay import parse_ebay_browse_response
from ingestion.connectors.leboncoin_api import LeBonCoinAPIConnector
from ingestion.connectors.vinted import VintedConnector
from ingestion.connectors.vinted_api import VintedAPIConnector


def _browse_item(seller: dict) -> dict:
    return {
        "itemId": "v1|123456|0",
        "legacyItemId": "123456",
        "title": "Sony WH-1000XM4",
        "price": {"value": "199.99", "currency": "EUR"},
        "condition": "Used",
        "itemWebUrl": "https://www.ebay.fr/itm/123456",
        "seller": seller,
    }


class TestEbaySellerRatingSemantics:
    def test_feedback_percentage_maps_to_five_point_rating(self):
        item = _browse_item({"username": "s", "feedbackScore": 1500, "feedbackPercentage": "99.0"})
        listings = parse_ebay_browse_response({"total": 1, "itemSummaries": [item]}, is_sold=False)

        assert listings[0].seller_rating == 4.95

    def test_feedback_score_alone_is_not_a_rating(self):
        item = _browse_item({"username": "s", "feedbackScore": 1500})
        listings = parse_ebay_browse_response({"total": 1, "itemSummaries": [item]}, is_sold=False)

        assert listings[0].seller_rating is None


class _FakeLbcResponse:
    def __init__(self, ads):
        self.ads = ads


class _FakeLbcClient:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def search(self, **filters):
        self.calls.append(filters)
        page = filters["page"]
        if page > 11:
            raise RuntimeError("pagination exceeded bounded test sentinel")
        if callable(self.pages):
            return _FakeLbcResponse(self.pages(page))
        return _FakeLbcResponse(self.pages.get(page, []))


class TestLeBonCoinAPIPagination:
    async def test_page_without_mappable_ads_stops_pagination(self):
        unmappable = [{"subject": "no id here", "price": 10} for _ in range(35)]
        connector = LeBonCoinAPIConnector(client=_FakeLbcClient(lambda page: unmappable))

        results = await connector.search_items(keyword="airpods", limit=100)

        assert results == []
        assert len(connector._client.calls) == 1

    async def test_pagination_is_capped(self):
        def full_page(page):
            base = page * 1000
            return [{"list_id": base + i, "subject": "AirPods", "price": 50} for i in range(35)]

        connector = LeBonCoinAPIConnector(client=_FakeLbcClient(full_page))

        results = await connector.search_items(keyword="airpods", limit=10_000)

        assert len(connector._client.calls) == LeBonCoinAPIConnector.MAX_PAGES
        assert len(results) == 35 * LeBonCoinAPIConnector.MAX_PAGES

    async def test_pagination_continues_to_next_page(self):
        pages = {
            1: [{"list_id": i, "subject": "AirPods", "price": 50} for i in range(1, 36)],
            2: [{"list_id": 100 + i, "subject": "AirPods", "price": 50} for i in range(5)],
        }
        connector = LeBonCoinAPIConnector(client=_FakeLbcClient(pages))

        results = await connector.search_items(keyword="airpods", limit=40)

        assert len(results) == 40
        assert [call["page"] for call in connector._client.calls] == [1, 2]


class TestVintedHtmlCondition:
    def test_condition_is_extracted_when_price_is_present(self):
        html = (
            '<div class="item"><a href="/items/123456-airpods-pro">AirPods Pro</a>'
            '<span class="price">45,00 €</span><span>Très bon état</span></div>'
        )
        element = BeautifulSoup(html, "html.parser").select_one("div.item")

        parsed = VintedConnector()._parse_item_element(element)

        assert parsed is not None
        assert parsed["price"] == 45.0
        assert parsed["condition"] == "très bon état"


@pytest.mark.parametrize("percentage", [None, "invalid", "NaN", "Infinity", -1, 101, True])
def test_ebay_invalid_feedback_is_unknown(percentage: Any) -> None:
    item = _browse_item({"feedbackScore": 1500, "feedbackPercentage": percentage})
    listing = parse_ebay_browse_response({"itemSummaries": [item]})[0]
    assert listing.seller_rating is None


@pytest.mark.parametrize("percentage, expected", [(0, 0.0), (100, 5.0), ("98.4", 4.92)])
def test_ebay_feedback_rating_boundaries(percentage: Any, expected: float) -> None:
    item = _browse_item({"feedbackPercentage": percentage})
    listing = parse_ebay_browse_response({"itemSummaries": [item]})[0]
    assert listing.seller_rating == expected


@pytest.mark.parametrize(
    "shipping_html, expected",
    [
        ("", None),
        ('<span class="shipping">Livraison disponible</span>', None),
        ('<span class="shipping">Livraison gratuite</span>', 0.0),
        ('<span class="shipping">Livraison 0,00 €</span>', 0.0),
        ('<span class="shipping">Livraison 3,50 €</span>', 3.5),
    ],
)
def test_vinted_shipping_requires_price_or_explicit_free_evidence(
    shipping_html: str, expected: float | None
) -> None:
    html = (
        '<div class="item"><a href="/items/123456-airpods-pro">AirPods Pro</a>'
        '<span class="price">45,00 €</span>' + shipping_html + "</div>"
    )
    element = BeautifulSoup(html, "html.parser").select_one("div.item")
    parsed = VintedConnector()._parse_item_element(element)
    assert parsed is not None
    assert parsed["shipping_cost"] == expected


async def test_leboncoin_listing_count_is_not_transaction_count() -> None:
    ad = SimpleNamespace(user=SimpleNamespace(registered_at=None, total_ads=123))
    client = SimpleNamespace(get_ad=lambda _: ad)
    detail = await LeBonCoinAPIConnector(client=client).fetch_detail("123", 1)
    assert detail is not None
    assert detail.seller_transaction_count is None


async def test_vinted_feedback_and_item_counts_are_not_transaction_count(monkeypatch) -> None:
    item = {"description": "Good condition", "photo_urls": []}

    class Scraper:
        async def item(self, listing_id: str) -> Any:
            return item

    @asynccontextmanager
    async def session(self):
        yield Scraper()

    monkeypatch.setattr(VintedAPIConnector, "_session", session)
    detail = await VintedAPIConnector().fetch_detail("123", 1)
    assert detail is not None
    assert detail.seller_transaction_count is None


@pytest.mark.parametrize(
    "percentage, expected",
    [("98.5", 4.92), ("99.5", 4.98), ("99.7", 4.98), ("99.9", 5.0)],
)
def test_ebay_rating_decimal_half_even_rounding(percentage: str, expected: float) -> None:
    item = _browse_item({"feedbackPercentage": percentage})
    listing = parse_ebay_browse_response({"itemSummaries": [item]})[0]
    assert listing.seller_rating == expected


def test_ebay_detail_feedback_count_is_not_transaction_count(monkeypatch) -> None:
    import httpx

    from ingestion.connectors import ebay

    monkeypatch.setattr(ebay, "_credentials_ready", lambda: True)
    monkeypatch.setattr(ebay, "_get_app_token_sync", lambda: "test-token")
    response = httpx.Response(
        200,
        request=httpx.Request("GET", "https://api.ebay.com/test"),
        json={"itemId": "v1|123456|0", "seller": {"feedbackScore": 1500}},
    )
    monkeypatch.setattr(ebay.httpx, "get", lambda *args, **kwargs: response)
    detail = ebay.fetch_detail("v1|123456|0", 1)
    assert detail is not None
    assert detail.seller_transaction_count is None


async def test_leboncoin_denial_is_not_retried_by_sdk(monkeypatch) -> None:
    from ingestion.connectors import leboncoin_api

    calls = []

    class Session:
        def request(self, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(ok=False, status_code=403)

    monkeypatch.setattr(leboncoin_api.lbc.Client, "_init_session", lambda *a, **k: Session())
    monkeypatch.setattr(leboncoin_api.settings, "scraping_proxy_url", None)
    connector = leboncoin_api.LeBonCoinAPIConnector()
    with pytest.raises(RuntimeError):
        await connector.search_items(keyword="test")
    assert len(calls) == 1


async def test_leboncoin_bootstrap_runs_off_event_loop(monkeypatch) -> None:
    import threading

    from ingestion.connectors import leboncoin_api

    caller_thread = threading.get_ident()
    bootstrap_threads = []

    class Session:
        def request(self, **kwargs):
            return SimpleNamespace(ok=True, json=lambda: {"ads": []})

    def bootstrap(*args, **kwargs):
        bootstrap_threads.append(threading.get_ident())
        return Session()

    monkeypatch.setattr(leboncoin_api.lbc.Client, "_init_session", bootstrap)
    assert await leboncoin_api.fetch_leboncoin_api_listings("test") == []
    assert len(bootstrap_threads) == 1
    assert bootstrap_threads[0] != caller_thread


class _CooldownRedis:
    def __init__(self) -> None:
        self.keys: dict[str, int | None] = {}

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.keys[key] = ex

    async def exists(self, key: str) -> int:
        return int(key in self.keys)


def _leboncoin_with_proxy(
    monkeypatch, statuses: list[int]
) -> tuple[Any, list[int], _CooldownRedis]:
    from ingestion.connectors import leboncoin_api

    bootstraps: list[int] = []
    redis = _CooldownRedis()

    class Session:
        def request(self, **kwargs):
            status = statuses.pop(0)
            return SimpleNamespace(ok=status == 200, status_code=status, json=lambda: {"ads": []})

    def bootstrap(*args, **kwargs):
        bootstraps.append(1)
        return Session()

    monkeypatch.setattr(leboncoin_api.lbc.Client, "_init_session", bootstrap)
    monkeypatch.setattr(
        leboncoin_api.settings, "scraping_proxy_url", "http://user:pass@proxy.test:1234"
    )
    monkeypatch.setattr(leboncoin_api, "_get_redis", lambda: redis)
    monkeypatch.setattr(leboncoin_api.LeBonCoinAPIConnector, "_cooldown_until", 0.0)
    return leboncoin_api, bootstraps, redis


async def test_leboncoin_denial_retries_on_a_fresh_proxy_session(monkeypatch) -> None:
    leboncoin_api, bootstraps, redis = _leboncoin_with_proxy(monkeypatch, [403, 200])
    connector = leboncoin_api.LeBonCoinAPIConnector()
    assert await connector.search_items(keyword="test") == []
    assert len(bootstraps) == 2
    assert redis.keys == {}


async def test_leboncoin_retry_leaves_the_denied_sticky_proxy_session(monkeypatch) -> None:
    leboncoin_api, bootstraps, _ = _leboncoin_with_proxy(monkeypatch, [403, 200])
    monkeypatch.setattr(
        leboncoin_api.settings, "scraping_proxy_session_suffix", "_session-{session}_lifetime-10m"
    )
    connector = leboncoin_api.LeBonCoinAPIConnector()
    denied_session = connector._proxy.password
    assert await connector.search_items(keyword="test") == []
    assert len(bootstraps) == 2
    assert connector._proxy.password != denied_session
    assert connector._client.proxy is connector._proxy


async def test_leboncoin_cooldown_starts_only_after_proxy_retries_are_exhausted(
    monkeypatch,
) -> None:
    leboncoin_api, bootstraps, redis = _leboncoin_with_proxy(monkeypatch, [403, 403, 403, 200])
    connector = leboncoin_api.LeBonCoinAPIConnector()
    with pytest.raises(RuntimeError, match="HTTP 403"):
        await connector.search_items(keyword="test")
    assert len(bootstraps) == 3
    assert redis.keys == {"ingestion:cooldown:leboncoin": 300}


async def test_leboncoin_detail_denial_retries_on_a_fresh_proxy_session(monkeypatch) -> None:
    from lbc.exceptions import DatadomeError

    from ingestion.connectors import leboncoin_api

    redis = _CooldownRedis()
    outcomes: list[Any] = [
        DatadomeError("Access blocked by Datadome"),
        SimpleNamespace(body="Très bon état", images=[], user=None),
    ]
    clients: list[Any] = []

    class Client:
        def __init__(self, **kwargs: Any) -> None:
            clients.append(self)

        def get_ad(self, listing_id: str) -> Any:
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

    monkeypatch.setattr(leboncoin_api.lbc, "Client", Client)
    monkeypatch.setattr(
        leboncoin_api.settings, "scraping_proxy_url", "http://user:pass@proxy.test:1234"
    )
    monkeypatch.setattr(leboncoin_api, "_get_redis", lambda: redis)
    monkeypatch.setattr(leboncoin_api.LeBonCoinAPIConnector, "_cooldown_until", 0.0)

    detail = await leboncoin_api.LeBonCoinAPIConnector().fetch_detail("123", 1)
    assert detail is not None
    assert detail.description == "Très bon état"
    assert len(clients) == 2
    assert redis.keys == {}


def test_leboncoin_proxy_pins_one_exit_ip_per_client(monkeypatch) -> None:
    from ingestion.connectors import leboncoin_api

    monkeypatch.setattr(
        leboncoin_api.settings, "scraping_proxy_url", "http://user:pa%40ss@proxy.test:1234"
    )
    monkeypatch.setattr(leboncoin_api.settings, "scraping_proxy_session_suffix", "")
    assert leboncoin_api._proxy_from_settings().password == "pa@ss"

    monkeypatch.setattr(
        leboncoin_api.settings, "scraping_proxy_session_suffix", "_session-{session}_lifetime-10m"
    )
    first = leboncoin_api._proxy_from_settings().password
    second = leboncoin_api._proxy_from_settings().password
    assert re.fullmatch(r"pa@ss_session-[0-9a-f]{8}_lifetime-10m", first)
    assert first != second


async def test_leboncoin_detail_denial_does_not_block_searches(monkeypatch) -> None:
    from lbc.exceptions import DatadomeError

    from ingestion.connectors import leboncoin_api

    redis = _CooldownRedis()
    detail_calls: list[str] = []

    class Client:
        def get_ad(self, listing_id: str) -> Any:
            detail_calls.append(listing_id)
            raise DatadomeError("Access blocked by Datadome")

        def search(self, **kwargs: Any) -> Any:
            return SimpleNamespace(ads=[])

    monkeypatch.setattr(leboncoin_api, "_get_redis", lambda: redis)
    monkeypatch.setattr(leboncoin_api.LeBonCoinAPIConnector, "_cooldown_until", 0.0)
    monkeypatch.setattr(leboncoin_api.LeBonCoinAPIConnector, "_detail_cooldown_until", 0.0)
    connector = leboncoin_api.LeBonCoinAPIConnector(client=Client())

    assert await connector.fetch_detail("1", 1) is None
    assert redis.keys == {"ingestion:cooldown:leboncoin_detail": 300}
    assert await connector.fetch_detail("2", 2) is None
    assert detail_calls == ["1"]
    assert await connector.search_items(keyword="test") == []


async def test_leboncoin_search_cooldown_also_pauses_details(monkeypatch) -> None:
    from ingestion.connectors import leboncoin_api

    redis = _CooldownRedis()
    await redis.set("ingestion:cooldown:leboncoin", "blocked", ex=300)
    monkeypatch.setattr(leboncoin_api, "_get_redis", lambda: redis)
    monkeypatch.setattr(leboncoin_api.LeBonCoinAPIConnector, "_cooldown_until", 0.0)
    monkeypatch.setattr(leboncoin_api.LeBonCoinAPIConnector, "_detail_cooldown_until", 0.0)

    def forbidden(listing_id: str) -> Any:
        raise AssertionError("No marketplace requests allowed during cooldown")

    connector = leboncoin_api.LeBonCoinAPIConnector(client=SimpleNamespace(get_ad=forbidden))
    assert await connector.fetch_detail("1", 1) is None
