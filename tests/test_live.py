"""Live smoke tests against google.com, deselected by default: run them with `pytest -m live`."""

import pytest

from serpwright import SearchOptions
from serpwright import search

pytestmark = pytest.mark.live


async def test_live_search():
    results = await search("python programming language", SearchOptions(max_results=3))
    assert len(results) == 3
    for r in results:
        assert r.link.startswith("https://")
        assert r.title
        assert r.website_name
        assert r.favicon_url.startswith("https://www.google.com/s2/favicons?")
    assert any("python.org" in r.favicon_url for r in results)
