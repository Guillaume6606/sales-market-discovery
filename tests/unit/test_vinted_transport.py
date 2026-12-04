import json
from types import SimpleNamespace
from typing import Any

import pytest
from curl_cffi.requests.exceptions import ConnectTimeout

from ingestion.connectors.vinted_transport import ReliableVintedScraper, VintedHTTPError

ITEM_PAGE = (
    "<html><head>"
    '<script type="application/ld+json">'
    + json.dumps(
        {
            "@type": "Product",
            "name": "Sony WH-1000XM4",
            "description": "Boîte d'origine\nCâble USB-C",
            "image": "https://images1.vinted.net/t/abc/f800/1.webp",
        }
    )
    + "</script></head><body></body></html>"
)


class FakeSession:
    """Stands in for ``curl_cffi.requests.AsyncSession``."""

    def __init__(self, responses: list[Any], cookies: dict[str, str] | None = None) -> None:
        self.responses = responses
        self.cookies = cookies if cookies is not None else {"access_token_web": "token"}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.closed = False

    async def get(self, url: str, **kwargs: Any) -> Any:
        self.calls.append((url, kwargs))
        response = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(response, Exception):
            raise response
        return response

    async def close(self) -> None:
        self.closed = True


def response(status: int, payload: Any = None, text: str = "") -> SimpleNamespace:
    return SimpleNamespace(status_code=status, text=text, json=lambda: payload)


def scraper(session: FakeSession) -> ReliableVintedScraper:
    client = ReliableVintedScraper("https://www.vinted.fr", session=session)
    client.RETRY_DELAY = 0
    return client


@pytest.mark.parametrize("status, expected", [(403, 1), (401, 1), (429, 1), (400, 1), (503, 3)])
async def test_bootstrap_bounds_http_failures(status: int, expected: int) -> None:
    session = FakeSession([response(status)])
    async with scraper(session) as client:
        with pytest.raises(VintedHTTPError) as failure:
            await client.refresh_cookie()
    assert failure.value.status_code == status
    assert len(session.calls) == expected
    assert session.closed


async def test_bootstrap_requests_the_french_site_and_requires_the_session_cookie() -> None:
    session = FakeSession([response(200)])
    async with scraper(session) as client:
        await client.refresh_cookie()
    url, kwargs = session.calls[0]
    assert url == "https://www.vinted.fr/"
    assert kwargs["headers"]["Accept-Language"] == "fr-FR,fr;q=0.9"

    without_cookie = FakeSession([response(200)], cookies={})
    async with scraper(without_cookie) as client:
        with pytest.raises(RuntimeError, match="no session cookie"):
            await client.refresh_cookie()


async def test_search_uses_the_catalogue_service_on_the_api_host() -> None:
    session = FakeSession([response(503), response(200, {"items": [{"id": 123, "title": "test"}]})])
    async with scraper(session) as client:
        items = await client.search({"search_text": "test"})
    assert items == [{"id": 123, "title": "test"}]
    assert len(session.calls) == 2
    url, kwargs = session.calls[-1]
    assert url == "https://api.vinted.fr/svc-catalogue/items"
    assert kwargs["params"] == {"search_text": "test"}


async def test_api_unauthorized_does_not_recurse() -> None:
    session = FakeSession([response(401)])
    async with scraper(session) as client:
        with pytest.raises(VintedHTTPError):
            await client.search({"search_text": "test"})
    assert len(session.calls) == 1


async def test_transport_failure_has_bounded_attempts() -> None:
    session = FakeSession([ConnectTimeout("connection timed out")])
    async with scraper(session) as client:
        with pytest.raises(ConnectTimeout):
            await client.refresh_cookie()
    assert len(session.calls) == 3


async def test_item_reads_description_and_photo_from_the_public_page() -> None:
    session = FakeSession([response(200, text=ITEM_PAGE)])
    async with scraper(session) as client:
        item = await client.item("123")
    assert session.calls[0][0] == "https://www.vinted.fr/items/123"
    assert item == {
        "description": "Boîte d'origine\nCâble USB-C",
        "photo_urls": ["https://images1.vinted.net/t/abc/f800/1.webp"],
    }


async def test_item_without_product_metadata_is_missing() -> None:
    session = FakeSession([response(200, text="<html></html>")])
    async with scraper(session) as client:
        assert await client.item("123") is None


async def test_connector_proxy_cleanup_and_forbidden_cooldown(monkeypatch) -> None:
    from ingestion.connectors import vinted_api

    session = FakeSession([response(403)])

    def scraper_factory(baseurl: str, *, config: dict[str, Any]) -> ReliableVintedScraper:
        assert config["proxy"] == "http://user:secret@proxy.test:8000"
        return ReliableVintedScraper(baseurl, session=session)

    monkeypatch.setattr(
        vinted_api.settings, "scraping_proxy_url", "http://user:secret@proxy.test:8000"
    )
    monkeypatch.setattr(vinted_api, "ReliableVintedScraper", scraper_factory)
    monkeypatch.setattr(vinted_api.VintedAPIConnector, "_cooldown_until", 0.0)
    connector = vinted_api.VintedAPIConnector()
    with pytest.raises(RuntimeError, match="HTTP 403") as failure:
        await connector.search_items("test")
    assert "secret" not in str(failure.value)
    assert failure.value.__suppress_context__
    assert await vinted_api.VintedAPIConnector().fetch_detail("123", 1) is None
    assert len(session.calls) == 1
    assert session.closed


async def test_connector_maps_catalogue_items_and_fetches_detail(monkeypatch) -> None:
    from ingestion.connectors import vinted_api

    item = {
        "id": 11036895341,
        "title": "Sony WH-1000XM4",
        "price": {"amount": "125.00", "currency_code": "EUR"},
        "url": "/items/11036895341-sony-wh-1000xm4",
        "item_box": {"first_line": "Sony", "second_line": "M · Très bon état"},
    }

    sessions = [
        FakeSession([response(200), response(200, {"items": [item]})]),
        FakeSession([response(200), response(200, text=ITEM_PAGE)]),
    ]

    def scraper_factory(baseurl: str, *, config: dict[str, Any]) -> ReliableVintedScraper:
        return ReliableVintedScraper(baseurl, session=sessions.pop(0))

    monkeypatch.setattr(vinted_api, "ReliableVintedScraper", scraper_factory)
    monkeypatch.setattr(vinted_api.VintedAPIConnector, "_cooldown_until", 0.0)
    monkeypatch.setattr(vinted_api, "_get_redis", lambda: SimpleNamespace())

    listings = await vinted_api.VintedAPIConnector().search_items("sony")
    assert len(listings) == 1
    listing = listings[0]
    assert listing.listing_id == "11036895341"
    assert listing.price == 125.0
    assert listing.url == "https://www.vinted.fr/items/11036895341-sony-wh-1000xm4"
    assert listing.brand == "Sony"
    assert listing.condition_raw == "Très bon état"

    detail = await vinted_api.VintedAPIConnector().fetch_detail(listing.listing_id, 1)
    assert detail is not None
    assert detail.description == "Boîte d'origine\nCâble USB-C"
    assert detail.photo_urls == ["https://images1.vinted.net/t/abc/f800/1.webp"]
