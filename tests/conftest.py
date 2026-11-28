from __future__ import annotations

from pathlib import Path

import pytest

from serpwright.scraper import Result

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def sample_results() -> list[Result]:
    return [
        Result(
            link="https://one.example/docs",
            title="First, with a comma",
            description='Says "hello" — and ünïcode',
            website_name="Site One",
            favicon_url="https://www.google.com/s2/favicons?sz=64&domain=one.example",
        ),
        Result(
            link="https://two.example/",
            title="Second",
            description="",
            website_name="two.example",
            favicon_url="https://www.google.com/s2/favicons?sz=64&domain=two.example",
        ),
    ]


@pytest.fixture
async def browser_page():
    """A real local Chromium page (no network needed); skipped if unavailable."""
    from patchright.async_api import Error
    from patchright.async_api import async_playwright

    async with async_playwright() as p:
        try:
            browser = await p.chromium.launch(channel="chromium", headless=True)
        except Error as e:
            pytest.skip(f"Chromium not installed ({e.message.splitlines()[0]})")
        page = await browser.new_page()
        yield page
        await browser.close()
