"""Core scraping logic: drive Chromium (via Patchright) and parse Google results.

Google serves results only to JavaScript-capable clients, so plain HTTP
requests don't work; this uses Patchright (a patched Playwright fork that
hides the usual automation leaks) with Chromium.

Google CAPTCHAs Chromium's real headless mode, so by default the browser runs
*headed* on a private, invisible Xvfb display instead.
"""

from __future__ import annotations

import html
import logging
import os
import random
import re
import shutil
import subprocess
import time
from collections.abc import Iterator
from contextlib import ExitStack
from contextlib import contextmanager
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from urllib.parse import parse_qs
from urllib.parse import urlencode
from urllib.parse import urljoin
from urllib.parse import urlparse

from patchright.sync_api import BrowserContext
from patchright.sync_api import Error as PWError
from patchright.sync_api import Page
from patchright.sync_api import TimeoutError as PWTimeout
from patchright.sync_api import sync_playwright

from .locales import browser_locale
from .locales import cr_param
from .locales import lr_param
from .locales import normalize_country

log = logging.getLogger("serpwright")

SEARCH_URL = "https://www.google.com/search"
DEFAULT_PROFILE = Path.home() / ".cache" / "serpwright-profile"
RESULTS_PER_PAGE = 10
MAX_PAGES = 20  # hard cap when paging until --max-results is reached
FAVICON_SERVICE = "https://www.google.com/s2/favicons?sz=64&domain="
PERIODS = {"hour": "h", "day": "d", "week": "w", "month": "m", "year": "y"}


@dataclass
class Result:
    link: str
    title: str
    description: str
    website_name: str
    favicon_url: str


RESULT_FIELDS = list(Result.__dataclass_fields__)


@dataclass
class SearchOptions:
    pages: int = 1
    """Result pages to fetch (ignored when ``max_results`` is set)."""
    max_results: int | None = None
    """Fetch pages until this many results are collected (up to MAX_PAGES)."""
    lang: str = "en"
    """Interface language (Google ``hl=``); results in other languages can still appear."""
    country: str | None = None
    """Search as if from this country (Google ``gl=``); biases ranking only."""
    only_languages: list[str] = field(default_factory=list)
    """Keep only pages written in these languages (Google ``lr=``), e.g. ["fr"]."""
    only_countries: list[str] = field(default_factory=list)
    """Keep only pages from these countries (Google ``cr=``), e.g. ["fr", "be"]."""
    period: str | None = None
    """Only results from the past hour/day/week/month/year (Google ``tbs=qdr:``)."""
    safe: bool = False
    """Enable SafeSearch filtering."""
    headful: bool = False
    """Show a real browser window (allows solving CAPTCHAs by hand)."""
    xvfb: bool = True
    """When not headful, run the headed browser on an invisible Xvfb display."""
    chrome: bool = False
    """Use installed Google Chrome instead of Patchright's bundled Chromium."""
    profile: Path | None = DEFAULT_PROFILE
    """Persistent browser profile (keeps consent/CAPTCHA cookies); None = throwaway."""
    delay: tuple[float, float] = (2.0, 5.0)
    """Random pause range (seconds) between result pages."""
    timeout: float = 30.0
    """Page navigation timeout in seconds."""
    resolve_links: bool = True
    """Resolve Google's /goto?url=<token> redirect links to real URLs."""
    resolve_retries: int = 4
    """Throttle pages to sit through per redirect before giving up."""
    captcha_wait: int = 180
    """Seconds to wait for a CAPTCHA to be solved by hand (headful only)."""
    extra_params: dict[str, str] = field(default_factory=dict)
    """Any other Google query parameters."""


class CaptchaError(RuntimeError):
    """Google served its 'unusual traffic' / reCAPTCHA page."""


# Runs inside the page. Anchors on <a> elements that contain an <h3>, which has
# been the stable shape of organic results for years, instead of relying on
# Google's obfuscated, frequently-changing class names.
EXTRACT_JS = r"""
() => {
  const root = document.querySelector('#rso') || document.querySelector('#search') || document.body;
  const out = [];
  const seen = new Set();
  for (const h3 of root.querySelectorAll('a h3')) {
    const a = h3.closest('a');
    if (!a) continue;
    const href = a.href || '';
    if (!href.startsWith('http')) continue;
    // Google now wraps result links in an opaque /goto?url=<token> redirect
    // (resolved later in Python). Drop any other Google-internal link.
    const isGoogle = /^https?:\/\/(www\.)?google\.[^/]+\//.test(href);
    if (isGoogle && !/\/(goto|url)\?/.test(href)) continue;
    if (seen.has(href)) continue;
    // Skip "People also ask", "Top stories" carousels, etc.
    if (a.closest('[jsname="yEVEwb"], g-section-with-header, g-scrolling-carousel, [data-initq]')) continue;
    seen.add(href);

    // The result block: walk up until the container also holds a snippet.
    let block = a;
    for (let i = 0; i < 8 && block.parentElement && block.parentElement !== root; i++) {
      block = block.parentElement;
      if (block.matches('[data-hveid], .g, .MjjYud')) {
        if (block.querySelector('[data-sncf], .VwiC3b, [style*="-webkit-line-clamp"]')) break;
      }
    }

    let snippet = '';
    const sn = block.querySelector('[data-sncf], .VwiC3b, [style*="-webkit-line-clamp"]');
    if (sn) {
      // Drop inline links such as the trailing "Read more".
      const c = sn.cloneNode(true);
      c.querySelectorAll('a').forEach(x => x.remove());
      snippet = c.textContent;
    }

    const cite = block.querySelector('cite');

    // Site name ("W3Schools"): a leaf <span> in the link header that is
    // neither the title nor the URL breadcrumb. .VuuXrf is the current class.
    let site = a.querySelector('.VuuXrf');
    if (!site) {
      site = [...a.querySelectorAll('span')].find(s =>
        !s.children.length && s.innerText.trim() && !s.closest('h3, cite'));
    }

    out.push({
      title: h3.innerText.trim(),
      url: href,
      displayed_url: cite ? cite.innerText.replace(/\s+/g, ' ').trim() : '',
      snippet: snippet.replace(/\s+/g, ' ').trim(),
      site_name: site ? site.innerText.trim() : '',
    });
  }
  return out;
}
"""

CONSENT_BUTTONS = [
    "button#L2AGLb",  # "Accept all" (consent.google.com)
    "button:has-text('Accept all')",
    "button:has-text('I agree')",
    "button:has-text('Tout accepter')",
    "button:has-text('Alle akzeptieren')",
    "button:has-text('Aceptar todo')",
]

GOOGLE_REDIRECT = re.compile(r"^https?://(www\.)?google\.[^/]+/(goto|url)\?")
META_REFRESH = re.compile(r'<meta[^>]+content="(\d+);\s*url=([^"]+)"', re.IGNORECASE)


def build_url(query: str, start: int, opts: SearchOptions) -> str:
    params: dict[str, str | int] = {
        "q": query,
        "hl": opts.lang,
        "num": RESULTS_PER_PAGE,
    }
    if start:
        params["start"] = start
    if opts.country:
        params["gl"] = normalize_country(opts.country)
    if opts.only_languages:
        params["lr"] = lr_param(opts.only_languages)
    if opts.only_countries:
        params["cr"] = cr_param(opts.only_countries)
    if opts.period:
        params["tbs"] = f"qdr:{PERIODS.get(opts.period, opts.period)}"
    if opts.safe:
        params["safe"] = "active"
    params.update(opts.extra_params)
    return f"{SEARCH_URL}?{urlencode(params)}"


def accept_consent(page: Page) -> None:
    """Dismiss the EU cookie-consent interstitial if it shows up."""
    if (
        "consent." not in page.url
        and not page.locator("form[action*='consent']").count()
    ):
        return
    for sel in CONSENT_BUTTONS:
        btn = page.locator(sel).first
        if btn.count() and btn.is_visible():
            log.info("accepting cookie consent")
            btn.click()
            page.wait_for_load_state("domcontentloaded")
            return


def is_captcha(page: Page) -> bool:
    return (
        "/sorry/" in page.url
        or page.locator("#captcha-form, iframe[src*='recaptcha']").count() > 0
    )


def handle_captcha(page: Page, opts: SearchOptions) -> None:
    if not opts.headful:
        raise CaptchaError(
            "Google returned a CAPTCHA. Slow down, run again later, or use --headful "
            "to solve it manually (the cookie is then kept in the browser profile)."
        )
    log.warning(
        "CAPTCHA detected - solve it in the browser window (waiting up to %ss)...",
        opts.captcha_wait,
    )
    deadline = time.time() + opts.captcha_wait
    while time.time() < deadline:
        page.wait_for_timeout(1000)
        if not is_captcha(page):
            return
    raise CaptchaError("CAPTCHA was not solved in time.")


def resolve_redirect(page: Page, href: str, retries: int = 4) -> str:
    """Turn a Google /goto?url=<token> link into its real target.

    The token is opaque, so the only way to get the destination is to ask
    Google: one request (same cookies as the browser) without following
    the redirect, then read the Location header.
    """
    if not GOOGLE_REDIRECT.match(href):
        return href
    q = parse_qs(urlparse(href).query)
    for key in ("url", "q"):  # legacy /url?q=https://... form
        if q.get(key, [""])[0].startswith("http"):
            return q[key][0]
    # After a couple of quick lookups Google answers with a "Validating your
    # request..." page: <meta http-equiv=refresh content="N;url=/goto?...">.
    # Honour it: wait N seconds, then follow the new link it hands out.
    url = href
    try:
        for _ in range(retries):
            resp = page.context.request.get(url, max_redirects=0, timeout=15_000)
            if loc := resp.headers.get("location"):
                return urljoin(url, loc)
            m = META_REFRESH.search(resp.text()) if resp.status == 200 else None
            if not m:
                break
            wait = min(int(m.group(1)), 10) + 0.5
            log.debug("redirect throttled, waiting %.1fs", wait)
            time.sleep(wait)
            url = urljoin(url, html.unescape(m.group(2)))
    except (
        PWError,
        ValueError,
    ) as e:  # network error/timeout (PWTimeout subclasses PWError), bad header
        log.debug("could not resolve %s: %s", href, e)
    log.info("left unresolved: %s", href[:80])
    return href  # keep the redirect link rather than lose the result


def result_host(link: str, displayed_url: str) -> str:
    """Domain of the result; falls back to the breadcrumb ("https://x.com › a › b")
    when the Google redirect could not be resolved."""
    if not GOOGLE_REDIRECT.match(link):
        return urlparse(link).hostname or ""
    first = displayed_url.split("›")[0].strip()
    return urlparse(first if "://" in first else f"https://{first}").hostname or ""


def _extract(page: Page, url: str, opts: SearchOptions) -> list[dict]:
    page.goto(url, wait_until="domcontentloaded")
    accept_consent(page)
    if is_captcha(page):
        handle_captcha(page, opts)
        page.goto(url, wait_until="domcontentloaded")
    try:
        page.wait_for_selector("#search a h3, #rso a h3", timeout=10_000)
    except PWTimeout:
        if is_captcha(page):
            handle_captcha(page, opts)
            return _extract(page, url, opts)
        return []  # no results (end of results or a layout we don't recognise)
    return page.evaluate(EXTRACT_JS)


def scrape_page(
    page: Page, url: str, opts: SearchOptions, limit: int | None = None
) -> list[Result]:
    raw = _extract(page, url, opts)[:limit]
    results = []
    for r in raw:
        link = (
            resolve_redirect(page, r["url"], opts.resolve_retries)
            if opts.resolve_links
            else r["url"]
        )
        host = result_host(link, r["displayed_url"])
        results.append(
            Result(
                link=link,
                title=r["title"],
                description=r["snippet"],
                website_name=r["site_name"] or host.removeprefix("www."),
                favicon_url=FAVICON_SERVICE + host if host else "",
            )
        )
    return results


@contextmanager
def virtual_display() -> Iterator[str | None]:
    """Start a private Xvfb X server and yield its DISPLAY (e.g. ":99").

    Google flags real headless Chromium (even Patchright's) and serves a
    CAPTCHA, but a normal headed browser passes. Running the headed browser
    on an invisible virtual screen gives headless behaviour without that.
    Yields None if Xvfb is not installed or fails to start.
    """
    if not shutil.which("Xvfb"):
        yield None
        return
    r, w = os.pipe()
    proc = subprocess.Popen(
        [
            "Xvfb",
            "-displayfd",
            str(w),
            "-screen",
            "0",
            "1920x1080x24",
            "-nolisten",
            "tcp",
        ],
        pass_fds=(w,),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    os.close(w)
    with os.fdopen(r) as f:
        num = f.readline().strip()  # Xvfb writes the display number once ready
    try:
        yield f":{num}" if num else None
    finally:
        proc.terminate()
        proc.wait()


def open_context(p, opts: SearchOptions, display: str | None) -> BrowserContext:
    # "chromium" = the full browser; the default chromium-headless-shell
    # build is a different, easily flagged binary.
    channel = "chrome" if opts.chrome else "chromium"
    headless = not opts.headful and display is None
    env = None
    if display:
        # Point the headed browser at the virtual screen. Drop WAYLAND_DISPLAY
        # so Chromium doesn't open a real window on the Wayland desktop.
        env = {k: v for k, v in os.environ.items() if k != "WAYLAND_DISPLAY"}
        env["DISPLAY"] = display
    # Per Patchright's guidance: no custom args/user agent and no fixed
    # viewport; those add fingerprintable differences from a real browser.
    # Keep navigator.language / Accept-Language consistent with hl + gl.
    locale = browser_locale(
        opts.lang, normalize_country(opts.country) if opts.country else None
    )
    kwargs = {"channel": channel, "headless": headless, "env": env, "locale": locale}
    if opts.profile:
        # A persistent profile keeps consent + CAPTCHA cookies between runs.
        opts.profile.mkdir(parents=True, exist_ok=True)
        ctx = p.chromium.launch_persistent_context(
            str(opts.profile), no_viewport=True, **kwargs
        )
    else:
        locale = kwargs.pop("locale")
        ctx = p.chromium.launch(**kwargs).new_context(no_viewport=True, locale=locale)
    ctx.set_default_navigation_timeout(opts.timeout * 1000)
    return ctx


def search(query: str, options: SearchOptions | None = None) -> list[Result]:
    """Run a Google search and return its organic results."""
    opts = options or SearchOptions()
    if opts.max_results is not None:
        pages = MAX_PAGES
    else:
        pages = opts.pages
    results: list[Result] = []
    seen: set[str] = set()
    with ExitStack() as stack:
        display = None
        if not opts.headful and opts.xvfb:
            display = stack.enter_context(virtual_display())
            if display is None:
                log.warning(
                    "Xvfb unavailable, falling back to real headless (likely CAPTCHA). "
                    "Install it with: sudo apt install xvfb"
                )
        p = stack.enter_context(sync_playwright())
        ctx = open_context(p, opts, display)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            for page_no in range(pages):
                remaining = (
                    None
                    if opts.max_results is None
                    else opts.max_results - len(results)
                )
                if remaining is not None and remaining <= 0:
                    break
                if page_no:
                    time.sleep(random.uniform(*opts.delay))
                url = build_url(query, page_no * RESULTS_PER_PAGE, opts)
                log.info("fetching page %d: %s", page_no + 1, url)
                # `limit` avoids resolving redirects we'd throw away; if dedup
                # leaves us short, the next page tops it up.
                new = [
                    r
                    for r in scrape_page(page, url, opts, limit=remaining)
                    if r.link not in seen
                ]
                log.info("page %d: %d new results", page_no + 1, len(new))
                if not new:
                    break
                for r in new:
                    seen.add(r.link)
                    results.append(r)
        finally:
            ctx.close()
    return results
