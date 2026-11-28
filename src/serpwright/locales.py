"""Language and country codes understood by Google Search.

Google has two kinds of locale parameters:

* Soft (bias only): ``hl`` sets the interface language and ``gl`` searches
  as if from a country. Results in other languages or from other countries
  still appear.
* Strict filters: ``lr=lang_xx`` keeps only pages in a language and
  ``cr=countryXX`` keeps only pages from a country. Several values can be
  combined with ``|``.
"""

from __future__ import annotations

import re

# Languages accepted by the ``lr`` filter (Google's documented list).
LANGUAGES: dict[str, str] = {
    "ar": "Arabic",
    "bg": "Bulgarian",
    "ca": "Catalan",
    "zh-CN": "Chinese (Simplified)",
    "zh-TW": "Chinese (Traditional)",
    "hr": "Croatian",
    "cs": "Czech",
    "da": "Danish",
    "nl": "Dutch",
    "en": "English",
    "et": "Estonian",
    "fi": "Finnish",
    "fr": "French",
    "de": "German",
    "el": "Greek",
    "iw": "Hebrew",
    "hu": "Hungarian",
    "is": "Icelandic",
    "id": "Indonesian",
    "it": "Italian",
    "ja": "Japanese",
    "ko": "Korean",
    "lv": "Latvian",
    "lt": "Lithuanian",
    "no": "Norwegian",
    "pl": "Polish",
    "pt": "Portuguese",
    "ro": "Romanian",
    "ru": "Russian",
    "sr": "Serbian",
    "sk": "Slovak",
    "sl": "Slovenian",
    "es": "Spanish",
    "sv": "Swedish",
    "tr": "Turkish",
}
# Common aliases -> Google's code.
LANGUAGE_ALIASES = {
    "he": "iw",
    "nb": "no",
    "nn": "no",
    "zh": "zh-CN",
    "zh-cn": "zh-CN",
    "zh-tw": "zh-TW",
    "zh-hans": "zh-CN",
    "zh-hant": "zh-TW",
}
# ISO 3166 code -> Google's country code where they differ.
COUNTRY_ALIASES = {"gb": "uk"}

_HL = re.compile(r"^[a-z]{2,3}(-[a-z0-9]{2,4})?$", re.IGNORECASE)
_COUNTRY = re.compile(r"^[a-z]{2}$", re.IGNORECASE)


def normalize_hl(code: str) -> str:
    """Interface language for ``hl``: any code like ``en``, ``fr``, ``pt-BR``."""
    code = code.strip().replace("_", "-")
    if not _HL.match(code):
        raise ValueError(
            f"invalid language code {code!r} (expected e.g. en, fr, pt-BR)"
        )
    base, _, region = code.partition("-")
    return f"{base.lower()}-{region.upper()}" if region else base.lower()


def normalize_lr_language(code: str) -> str:
    """Language for the strict ``lr`` filter; must be one Google supports."""
    code = code.strip().replace("_", "-")
    code = LANGUAGE_ALIASES.get(code.lower(), code)
    match = next((k for k in LANGUAGES if k.lower() == code.lower()), None)
    if not match:
        raise ValueError(f"unsupported filter language {code!r}; see --list-languages")
    return match


def normalize_country(code: str) -> str:
    """Two-letter country code (ISO 3166-1 alpha-2), lower-case, Google spelling."""
    code = code.strip().lower()
    if not _COUNTRY.match(code):
        raise ValueError(
            f"invalid country code {code!r} (expected 2 letters, e.g. us, fr, de)"
        )
    return COUNTRY_ALIASES.get(code, code)


def lr_param(languages: list[str]) -> str:
    """["fr", "en"] -> "lang_fr|lang_en"."""
    return "|".join(f"lang_{normalize_lr_language(c)}" for c in languages)


def cr_param(countries: list[str]) -> str:
    """["fr", "be"] -> "countryFR|countryBE"."""
    return "|".join(f"country{normalize_country(c).upper()}" for c in countries)


def browser_locale(lang: str, country: str | None) -> str:
    """Browser locale (drives Accept-Language and navigator.language), consistent
    with the search settings: ("fr", "ca") -> "fr-CA", ("en", None) -> "en"."""
    if "-" in lang or not country:
        return lang
    return f"{lang}-{('gb' if country == 'uk' else country).upper()}"
