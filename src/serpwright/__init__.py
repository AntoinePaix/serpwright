"""Scrape organic Google search results with a stealth browser (Patchright)."""

from importlib.metadata import PackageNotFoundError
from importlib.metadata import version

try:
    __version__ = version("serpwright")
except PackageNotFoundError:  # running from a source checkout without install
    __version__ = "0.0.0"

from serpwright.scraper import CaptchaError
from serpwright.scraper import Result
from serpwright.scraper import SearchOptions
from serpwright.scraper import search
from serpwright.scraper import search_sync

__all__ = [
    "CaptchaError",
    "Result",
    "SearchOptions",
    "__version__",
    "search",
    "search_sync",
]
