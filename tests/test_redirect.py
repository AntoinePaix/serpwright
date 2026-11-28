"""resolve_redirect() against a fake request client: no browser, no network."""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
from types import SimpleNamespace

import pytest
from patchright.async_api import Error as PWError

from serpwright import scraper
from serpwright.scraper import ResolveState
from serpwright.scraper import resolve_redirect

GOTO = "https://www.google.com/goto?url=TOKEN"


@dataclass
class FakeResponse:
    status: int = 200
    headers: dict = field(default_factory=dict)
    body: str = ""

    async def text(self) -> str:
        return self.body


class FakeRequest:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.urls: list[str] = []

    async def get(self, url, **kwargs):
        assert kwargs["max_redirects"] == 0  # must never follow the redirect
        self.urls.append(url)
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def fake_page(*responses):
    request = FakeRequest(*responses)
    return SimpleNamespace(context=SimpleNamespace(request=request)), request


def throttle_page(seconds: int, next_url: str) -> FakeResponse:
    return FakeResponse(
        body=f'<html><head><meta content="{seconds};url={next_url}" '
        'http-equiv="refresh"></head><body>Validating your request…</body></html>'
    )


@pytest.fixture
def sleeps(monkeypatch):
    waited: list[float] = []

    async def fake_sleep(seconds):
        waited.append(seconds)

    monkeypatch.setattr(scraper.asyncio, "sleep", fake_sleep)
    return waited


async def test_non_google_link_is_returned_untouched():
    page, request = fake_page()
    assert await resolve_redirect(page, "https://example.com/x") == "https://example.com/x"
    assert request.urls == []


@pytest.mark.parametrize("key", ["q", "url"])
async def test_legacy_url_form_is_decoded_locally(key):
    page, request = fake_page()
    href = f"https://www.google.com/url?{key}=https://example.com/page&sa=U"
    assert await resolve_redirect(page, href) == "https://example.com/page"
    assert request.urls == []


async def test_302_location_is_returned():
    page, _ = fake_page(FakeResponse(302, {"location": "https://dest.example/a"}))
    assert await resolve_redirect(page, GOTO) == "https://dest.example/a"


async def test_throttle_page_is_waited_out_then_followed(sleeps):
    page, request = fake_page(
        throttle_page(3, "/goto?url=NEW&amp;x=1"),
        FakeResponse(302, {"location": "https://dest.example/"}),
    )
    assert await resolve_redirect(page, GOTO) == "https://dest.example/"
    assert request.urls == [GOTO, "https://www.google.com/goto?url=NEW&x=1"]
    assert sleeps == [3.5]


async def test_full_wait_is_honoured_up_to_max_wait(sleeps):
    page, _ = fake_page(
        throttle_page(12, "/goto?url=NEW"),
        FakeResponse(302, {"location": "https://dest.example/"}),
    )
    assert await resolve_redirect(page, GOTO, max_wait=15) == "https://dest.example/"
    assert sleeps == [12.5]  # the full wait, not capped


async def test_wait_over_max_gives_up_for_the_run(sleeps, caplog):
    state = ResolveState()
    page, request = fake_page(throttle_page(54, "/goto?url=NEW"))
    assert await resolve_redirect(page, GOTO, max_wait=15, state=state) == GOTO
    assert state.gave_up
    assert sleeps == []  # never requests again before the wait is over
    assert len(request.urls) == 1
    assert "wait 54s" in caplog.text

    # Later links in the same run aren't looked up at all.
    page2, request2 = fake_page()
    assert await resolve_redirect(page2, GOTO + "2", state=state) == GOTO + "2"
    assert request2.urls == []


async def test_give_up_warning_is_logged_once(sleeps, caplog):
    state = ResolveState()
    for _ in range(2):
        page, _ = fake_page(throttle_page(60, "/goto?url=NEW"))
        await resolve_redirect(page, GOTO, max_wait=15, state=state)
    assert caplog.text.count("keeping redirect links for the rest of this run") == 1


async def test_gives_up_after_retries(sleeps):
    page, request = fake_page(*(throttle_page(1, "/goto?url=N") for _ in range(3)))
    assert await resolve_redirect(page, GOTO, retries=3) == GOTO
    assert len(request.urls) == 3


async def test_unexpected_page_keeps_redirect_link():
    page, _ = fake_page(FakeResponse(200, body="<html>nothing useful</html>"))
    assert await resolve_redirect(page, GOTO) == GOTO


async def test_network_error_keeps_redirect_link():
    page, _ = fake_page(PWError("net::ERR_CONNECTION_RESET"))
    assert await resolve_redirect(page, GOTO) == GOTO
