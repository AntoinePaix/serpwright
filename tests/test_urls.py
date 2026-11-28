from urllib.parse import parse_qs
from urllib.parse import urlparse

import pytest

from serpwright.scraper import SearchOptions
from serpwright.scraper import build_url
from serpwright.scraper import result_host


def params(url: str) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}


def test_build_url_defaults():
    url = build_url("python tutorial", 0, SearchOptions())
    assert url.startswith("https://www.google.com/search?")
    assert params(url) == {"q": "python tutorial", "hl": "en", "num": "10"}


def test_build_url_all_options():
    opts = SearchOptions(
        lang="fr",
        country="gb",
        only_languages=["fr", "en"],
        only_countries=["fr", "be"],
        period="week",
        safe=True,
        extra_params={"filter": "0"},
    )
    assert params(build_url("crêpes", 20, opts)) == {
        "q": "crêpes",
        "hl": "fr",
        "num": "10",
        "start": "20",
        "gl": "uk",
        "lr": "lang_fr|lang_en",
        "cr": "countryFR|countryBE",
        "tbs": "qdr:w",
        "safe": "active",
        "filter": "0",
    }


def test_build_url_rejects_bad_codes():
    with pytest.raises(ValueError):
        build_url("q", 0, SearchOptions(only_languages=["xx"]))


@pytest.mark.parametrize(
    ("link", "displayed", "expected"),
    [
        ("https://www.one.example/a/b", "", "www.one.example"),
        (
            "https://www.google.com/goto?url=T",
            "https://two.example › a › b",
            "two.example",
        ),
        ("https://www.google.com/goto?url=T", "three.example › x", "three.example"),
        ("https://www.google.com/goto?url=T", "", ""),
    ],
)
def test_result_host(link, displayed, expected):
    assert result_host(link, displayed) == expected
