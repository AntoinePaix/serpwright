import pytest

from serpwright.locales import LANGUAGES
from serpwright.locales import browser_locale
from serpwright.locales import cr_param
from serpwright.locales import lr_param
from serpwright.locales import normalize_country
from serpwright.locales import normalize_hl
from serpwright.locales import normalize_lr_language


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("en", "en"),
        ("FR", "fr"),
        ("pt-br", "pt-BR"),
        ("en_US", "en-US"),
        (" de ", "de"),
    ],
)
def test_normalize_hl(code, expected):
    assert normalize_hl(code) == expected


@pytest.mark.parametrize("code", ["", "e", "english", "en--US", "en_", "1a"])
def test_normalize_hl_rejects(code):
    with pytest.raises(ValueError, match="invalid language code"):
        normalize_hl(code)


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("fr", "fr"),
        ("zh-cn", "zh-CN"),
        ("zh_TW", "zh-TW"),
        ("zh", "zh-CN"),
        ("he", "iw"),
        ("nb", "no"),
    ],
)
def test_normalize_lr_language(code, expected):
    assert normalize_lr_language(code) == expected


def test_normalize_lr_language_rejects_unsupported():
    with pytest.raises(ValueError, match="unsupported filter language 'xx'"):
        normalize_lr_language("xx")


def test_every_listed_language_normalizes_to_itself():
    for code in LANGUAGES:
        assert normalize_lr_language(code) == code


@pytest.mark.parametrize(
    ("code", "expected"), [("us", "us"), ("FR", "fr"), ("gb", "uk"), ("uk", "uk")]
)
def test_normalize_country(code, expected):
    assert normalize_country(code) == expected


@pytest.mark.parametrize("code", ["fra", "f", "", "1x"])
def test_normalize_country_rejects(code):
    with pytest.raises(ValueError, match="invalid country code"):
        normalize_country(code)


def test_lr_param_joins_with_pipe():
    assert lr_param(["fr", "he"]) == "lang_fr|lang_iw"


def test_cr_param_uppercases_and_maps_gb():
    assert cr_param(["fr", "gb"]) == "countryFR|countryUK"


@pytest.mark.parametrize(
    ("lang", "country", "expected"),
    [
        ("en", None, "en"),
        ("fr", "ca", "fr-CA"),
        ("en", "uk", "en-GB"),  # Google's "uk" is ISO "GB" in a browser locale
        ("pt-BR", "us", "pt-BR"),  # explicit region wins
    ],
)
def test_browser_locale(lang, country, expected):
    assert browser_locale(lang, country) == expected
