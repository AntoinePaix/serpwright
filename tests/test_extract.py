"""Parsing against a local fixture page in a real Chromium (requests are intercepted:
nothing reaches Google)."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from serpwright.scraper import CaptchaError
from serpwright.scraper import SearchOptions
from serpwright.scraper import _extract
from serpwright.scraper import scrape_page
from serpwright.scraper import virtual_display

FIXTURE = (Path(__file__).parent / "fixtures" / "serp.html").read_text(encoding="utf-8")
URL = "https://www.google.com/search?q=test+query&hl=en&num=10"
CAPTCHA = '<html><body><form id="captcha-form"><div class="g-recaptcha"></div></form></body></html>'


async def serve(page, html: str):
    async def handler(route):
        await route.fulfill(status=200, content_type="text/html", body=html)

    await page.route("**/*", handler)


async def test_extract_organic_results(browser_page):
    await serve(browser_page, FIXTURE)
    raw = await _extract(browser_page, URL, SearchOptions())

    assert [r["title"] for r in raw] == [
        "First result title",
        "Second result title",
        "Third result title",
    ]  # PAA, Google-internal link and duplicate skipped
    first, second, third = raw
    assert first["url"] == "https://www.google.com/goto?url=TOKEN_ONE"
    assert first["site_name"] == "Site One"
    assert (
        first["snippet"] == "First snippet text."
    )  # whitespace squashed, "Read more" dropped
    assert first["displayed_url"] == "https://www.one.example › docs › page"
    assert second["url"] == "https://two.example/article"
    assert second["site_name"] == "Two Example"  # fallback span
    assert second["snippet"] == "Second snippet."
    assert third["snippet"] == ""
    assert third["site_name"] == ""


async def test_scrape_page_builds_results(browser_page):
    await serve(browser_page, FIXTURE)
    results = await scrape_page(
        browser_page, URL, SearchOptions(resolve_links=False), limit=2
    )

    assert len(results) == 2
    one, two = results
    assert one.link == "https://www.google.com/goto?url=TOKEN_ONE"  # not resolved
    assert one.website_name == "Site One"
    assert (
        one.favicon_url
        == "https://www.google.com/s2/favicons?sz=64&domain=www.one.example"
    )
    assert two.link == "https://two.example/article"
    assert two.description == "Second snippet."


async def test_no_results_page_returns_empty(browser_page, monkeypatch):
    await serve(
        browser_page, "<html><body><div id='search'>No results</div></body></html>"
    )
    # Don't wait the full 10 s for results that will never come.
    orig = browser_page.wait_for_selector

    async def quick_wait(selector, **kw):
        return await orig(selector, **{**kw, "timeout": 300})

    monkeypatch.setattr(browser_page, "wait_for_selector", quick_wait)
    assert await _extract(browser_page, URL, SearchOptions()) == []


async def test_captcha_raises_when_not_headful(browser_page):
    await serve(browser_page, CAPTCHA)
    with pytest.raises(CaptchaError, match="CAPTCHA"):
        await _extract(browser_page, URL, SearchOptions(headful=False))


@pytest.mark.skipif(not shutil.which("Xvfb"), reason="Xvfb not installed")
async def test_virtual_display_starts_and_stops():
    async with virtual_display() as display:
        assert display and display.startswith(":")
        socket = Path(f"/tmp/.X11-unix/X{display[1:]}")
        assert socket.exists()
    assert not socket.exists()
