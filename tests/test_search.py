"""Paging logic of search() and concurrency of scrape_page(), with the browser stubbed out."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from urllib.parse import parse_qs
from urllib.parse import urlparse

import pytest

from serpwright import scraper
from serpwright.scraper import ResolveState
from serpwright.scraper import Result
from serpwright.scraper import SearchOptions
from serpwright.scraper import scrape_page
from serpwright.scraper import search


def result(link: str) -> Result:
    return Result(link=link, title=link, description="", website_name="", favicon_url="")


@pytest.fixture
def fake_browser(monkeypatch):
    """Replace the browser with fakes. Fill `.pages` (start offset -> results);
    `.calls` records each page fetch and `.context` is the fake browser context."""
    pages: dict[int, list[Result]] = {}
    calls: list[dict] = []
    calls_state: list = []

    class FakeContext:
        def __init__(self):
            self.pages = [object()]
            self.closed = False

        async def close(self):
            self.closed = True

    context = FakeContext()

    @asynccontextmanager
    async def fake_playwright():
        yield SimpleNamespace()

    async def fake_open_context(p, opts, display):
        return context

    async def fake_scrape_page(page, url, opts, limit=None, state=None):
        calls_state.append(state)
        start = int(parse_qs(urlparse(url).query).get("start", ["0"])[0])
        calls.append({"start": start, "limit": limit})
        return pages.get(start, [])[:limit]

    monkeypatch.setattr(scraper, "async_playwright", fake_playwright)
    monkeypatch.setattr(scraper, "open_context", fake_open_context)
    monkeypatch.setattr(scraper, "scrape_page", fake_scrape_page)
    return SimpleNamespace(pages=pages, calls=calls, states=calls_state, context=context)


OPTS = {"headless": True, "delay": (0, 0), "profile": None}


async def test_fetches_requested_number_of_pages(fake_browser):
    fake_browser.pages.update({0: [result("a"), result("b")], 10: [result("c")], 20: [result("d")]})
    out = await search("q", SearchOptions(pages=2, **OPTS))
    assert [r.link for r in out] == ["a", "b", "c"]
    assert [c["start"] for c in fake_browser.calls] == [0, 10]
    assert fake_browser.context.closed


async def test_stops_when_a_page_has_no_new_results(fake_browser):
    fake_browser.pages.update({0: [result("a")], 10: [result("a")]})  # only a duplicate
    out = await search("q", SearchOptions(pages=5, **OPTS))
    assert [r.link for r in out] == ["a"]
    assert len(fake_browser.calls) == 2


async def test_max_results_pages_until_reached_and_truncates(fake_browser):
    fake_browser.pages.update(
        {
            0: [result(f"p0-{i}") for i in range(8)],
            10: [result(f"p1-{i}") for i in range(8)],
        }
    )
    out = await search("q", SearchOptions(max_results=11, **OPTS))
    assert len(out) == 11
    # The second page is only asked for what is still missing.
    assert fake_browser.calls == [{"start": 0, "limit": 11}, {"start": 10, "limit": 3}]


async def test_dedup_across_pages(fake_browser):
    fake_browser.pages.update({0: [result("a"), result("b")], 10: [result("b"), result("c")]})
    out = await search("q", SearchOptions(pages=2, **OPTS))
    assert [r.link for r in out] == ["a", "b", "c"]


async def test_scrape_page_respects_resolve_concurrency(monkeypatch):
    raw = [
        {
            "url": f"https://www.google.com/goto?url={i}",
            "title": f"t{i}",
            "displayed_url": f"site{i}.example › x",
            "snippet": "",
            "site_name": "",
        }
        for i in range(6)
    ]
    running = peak = 0

    async def fake_extract(page, url, opts):
        return raw

    async def fake_resolve(page, href, retries, max_wait, state):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        return "https://dest.example/" + href.rsplit("=", 1)[1]

    monkeypatch.setattr(scraper, "_extract", fake_extract)
    monkeypatch.setattr(scraper, "resolve_redirect", fake_resolve)

    out = await scrape_page(None, "u", SearchOptions(resolve_links=True, resolve_concurrency=2))
    assert peak == 2
    assert [r.link for r in out] == [f"https://dest.example/{i}" for i in range(6)]  # order kept
    assert out[0].favicon_url.endswith("domain=dest.example")
    assert out[0].website_name == "dest.example"


async def test_scrape_page_without_resolving_uses_breadcrumb_host(monkeypatch):
    raw = [
        {
            "url": "https://www.google.com/goto?url=T",
            "title": "t",
            "displayed_url": "https://www.site.example › a",
            "snippet": "s",
            "site_name": "",
        }
    ]

    async def fake_extract(page, url, opts):
        return raw

    monkeypatch.setattr(scraper, "_extract", fake_extract)
    [r] = await scrape_page(None, "u", SearchOptions(resolve_links=False))
    assert r.link == "https://www.google.com/goto?url=T"
    assert r.website_name == "site.example"
    assert r.favicon_url.endswith("domain=www.site.example")


async def test_headful_and_headless_are_exclusive():
    with pytest.raises(ValueError, match="mutually exclusive"):
        await search("q", SearchOptions(headful=True, headless=True))


def test_links_are_not_resolved_by_default():
    assert SearchOptions().resolve_links is False


async def test_search_shares_one_resolve_state_across_pages(fake_browser):
    fake_browser.pages.update({0: [result("a")], 10: [result("b")]})
    await search("q", SearchOptions(pages=2, **OPTS))
    first, second = fake_browser.states
    assert first is second
    assert isinstance(first, ResolveState)


def raw_result(href: str) -> dict:
    return {"url": href, "title": "t", "displayed_url": "site.example › x", "snippet": "", "site_name": ""}


async def test_scrape_page_resolves_each_link_once_per_run(monkeypatch):
    looked_up: list[str] = []

    async def fake_extract(page, url, opts):
        return [raw_result("https://www.google.com/goto?url=A"), raw_result("https://www.google.com/goto?url=B")]

    async def fake_resolve(page, href, retries, max_wait, state):
        looked_up.append(href)
        return "https://dest.example/" + href[-1]

    monkeypatch.setattr(scraper, "_extract", fake_extract)
    monkeypatch.setattr(scraper, "resolve_redirect", fake_resolve)
    state = ResolveState()
    opts = SearchOptions(resolve_links=True)
    first = await scrape_page(None, "u", opts, state=state)
    second = await scrape_page(None, "u", opts, state=state)  # same links again (e.g. a later page)
    assert looked_up == ["https://www.google.com/goto?url=A", "https://www.google.com/goto?url=B"]
    assert [r.link for r in second] == [r.link for r in first] == ["https://dest.example/A", "https://dest.example/B"]


async def test_scrape_page_does_not_cache_failures(monkeypatch):
    calls = 0

    async def fake_extract(page, url, opts):
        return [raw_result("https://www.google.com/goto?url=A")]

    async def fake_resolve(page, href, retries, max_wait, state):
        nonlocal calls
        calls += 1
        return href  # unresolved

    monkeypatch.setattr(scraper, "_extract", fake_extract)
    monkeypatch.setattr(scraper, "resolve_redirect", fake_resolve)
    state = ResolveState()
    for _ in range(2):
        await scrape_page(None, "u", SearchOptions(resolve_links=True), state=state)
    assert calls == 2
    assert state.cache == {}
