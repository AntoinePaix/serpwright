"""Scrape organic Google search results with a stealth browser (Patchright)."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("serpwright")
except PackageNotFoundError:  # running from a source checkout without install
    __version__ = "0.0.0"

from .scraper import CaptchaError, Result, SearchOptions, search

__all__ = ["CaptchaError", "Result", "SearchOptions", "search", "__version__"]
