"""Core scraping logic: drive Chromium (via Patchright) and parse Google results.

Google serves results only to JavaScript-capable clients, so plain HTTP
requests don't work; this uses Patchright (a patched Playwright fork that
hides the usual automation leaks) with Chromium.

Google CAPTCHAs Chromium's real headless mode, so by default the browser runs
*headed* on a private, invisible Xvfb display instead.
"""

from __future__ import annotations

import asyncio
import html
import logging
import os
import random
import re
import shutil
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from contextlib import asynccontextmanager
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from urllib.parse import parse_qs
from urllib.parse import urlencode
from urllib.parse import urljoin
from urllib.parse import urlparse

from patchright.async_api import BrowserContext
from patchright.async_api import Error as PWError
from patchright.async_api import Page
from patchright.async_api import Playwright
from patchright.async_api import TimeoutError as PWTimeout
from patchright.async_api import async_playwright

from serpwright.locales import browser_locale
from serpwright.locales import cr_param
from serpwright.locales import lr_param
from serpwright.locales import normalize_country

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
    headless: bool = False
    """Use Chromium's real headless mode. Google often answers it with a
    CAPTCHA (especially with a fresh profile), which is why the default (neither headful nor headless) is a
    headed browser on an invisible Xvfb display."""
    chrome: bool = False
    """Use installed Google Chrome instead of Patchright's bundled Chromium."""
    profile: Path | None = DEFAULT_PROFILE
    """Persistent browser profile (keeps consent/CAPTCHA cookies); None = throwaway."""
    delay: tuple[float, float] = (2.0, 5.0)
    """Random pause range (seconds) between result pages."""
    timeout: float = 30.0
    """Page navigation timeout in seconds."""
    resolve_links: bool = False
    """Resolve Google's /goto?url=<token> redirect links to real URLs (slow:
    Google rate-limits the lookups). Off by default: links stay Google redirects."""
    resolve_retries: int = 4
    """Throttle pages to sit through per redirect before giving up."""
    resolve_concurrency: int = 1
    """Redirect links resolved in parallel (1 = one at a time, gentlest)."""
    resolve_max_wait: float = 15.0
    """Longest "Validating your request" wait (seconds) to sit through. If Google asks
    for more, stop resolving for the rest of the run and keep the redirect links."""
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


async def accept_consent(page: Page) -> None:
    """Dismiss the EU cookie-consent interstitial if it shows up."""
    if "consent." not in page.url and not await page.locator("form[action*='consent']").count():
        return
    for sel in CONSENT_BUTTONS:
        btn = page.locator(sel).first
        if await btn.count() and await btn.is_visible():
            log.info("accepting cookie consent")
            await btn.click()
            await page.wait_for_load_state("domcontentloaded")
            return


async def is_captcha(page: Page) -> bool:
    return "/sorry/" in page.url or await page.locator("#captcha-form, iframe[src*='recaptcha']").count() > 0


async def handle_captcha(page: Page, opts: SearchOptions) -> None:
    if not opts.headful:
        raise CaptchaError(
            "Google returned a CAPTCHA. Slow down, run again later, or use --headful "
            "to solve it manually (the cookie is then kept in the browser profile)."
        )
    log.warning(
        "CAPTCHA detected - solve it in the browser window (waiting up to %ss)...",
        opts.captcha_wait,
    )
    loop = asyncio.get_running_loop()
    deadline = loop.time() + opts.captcha_wait
    while loop.time() < deadline:
        await page.wait_for_timeout(1000)
        if not await is_captcha(page):
            return
    raise CaptchaError("CAPTCHA was not solved in time.")


@dataclass
class ResolveState:
    """Redirect resolution state shared by every page of one search run."""

    cache: dict[str, str] = field(default_factory=dict)
    """Redirect link -> resolved link, so a link is looked up once per run."""
    gave_up: bool = False
    """Set once Google asks for a wait longer than ``resolve_max_wait``."""


async def resolve_redirect(
    page: Page,
    href: str,
    retries: int = 4,
    max_wait: float = 15.0,
    state: ResolveState | None = None,
) -> str:
    """Turn a Google /goto?url=<token> link into its real target.

    The token is encrypted, so the only way to get the destination is to ask
    Google: one request without following the redirect, then read the
    Location header. On failure the redirect link itself is returned.
    """
    if not GOOGLE_REDIRECT.match(href):
        return href
    q = parse_qs(urlparse(href).query)
    for key in ("url", "q"):  # legacy /url?q=https://... form
        if q.get(key, [""])[0].startswith("http"):
            return q[key][0]
    state = state or ResolveState()
    # After a couple of quick lookups Google answers with a "Validating your
    # request..." page: <meta http-equiv=refresh content="N;url=/goto?...">.
    # Honour it: wait the full N seconds, then follow the new link it hands
    # out. Requesting earlier only gets another throttle page and makes the
    # next waits longer, so a wait over max_wait ends resolution for the run.
    url = href
    try:
        for _ in range(retries):
            if state.gave_up:
                break
            resp = await page.context.request.get(url, max_redirects=0, timeout=15_000)
            if loc := resp.headers.get("location"):
                return urljoin(url, loc)
            m = META_REFRESH.search(await resp.text()) if resp.status == 200 else None
            if not m:
                break
            wait = int(m.group(1))
            if wait > max_wait:
                if not state.gave_up:
                    state.gave_up = True
                    log.warning(
                        "Google asks to wait %ss before resolving more links (limit: %ss); "
                        "keeping redirect links for the rest of this run",
                        wait,
                        max_wait,
                    )
                break
            log.debug("redirect throttled, waiting %ss", wait)
            await asyncio.sleep(wait + 0.5)
            url = urljoin(url, html.unescape(m.group(2)))
    # Network error/timeout (PWTimeout subclasses PWError), or a bad header.
    except (PWError, ValueError) as e:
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


async def _extract(page: Page, url: str, opts: SearchOptions) -> list[dict]:
    await page.goto(url, wait_until="domcontentloaded")
    await accept_consent(page)
    if await is_captcha(page):
        await handle_captcha(page, opts)
        await page.goto(url, wait_until="domcontentloaded")
    try:
        await page.wait_for_selector("#search a h3, #rso a h3", timeout=10_000)
    except PWTimeout:
        if await is_captcha(page):
            await handle_captcha(page, opts)
            return await _extract(page, url, opts)
        return []  # no results (end of results or a layout we don't recognise)
    return await page.evaluate(EXTRACT_JS)


async def scrape_page(
    page: Page,
    url: str,
    opts: SearchOptions,
    limit: int | None = None,
    state: ResolveState | None = None,
) -> list[Result]:
    raw = (await _extract(page, url, opts))[:limit]

    if opts.resolve_links:
        state = state or ResolveState()
        # Bounded concurrency: Google rate-limits redirect lookups, so going
        # wide only helps while each lookup is mostly waiting.
        sem = asyncio.Semaphore(opts.resolve_concurrency)

        async def resolve(href: str) -> None:
            async with sem:
                link = await resolve_redirect(page, href, opts.resolve_retries, opts.resolve_max_wait, state)
                if link != href:  # only cache successes; failures may resolve later
                    state.cache[href] = link

        # Each unique link is looked up once per run.
        todo = [h for h in dict.fromkeys(r["url"] for r in raw) if h not in state.cache]
        await asyncio.gather(*(resolve(h) for h in todo))
        links = [state.cache.get(r["url"], r["url"]) for r in raw]
    else:
        links = [r["url"] for r in raw]

    results = []
    for r, link in zip(raw, links, strict=True):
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


@asynccontextmanager
async def virtual_display() -> AsyncIterator[str | None]:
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
    proc = await asyncio.create_subprocess_exec(
        "Xvfb",
        "-displayfd",
        str(w),
        "-screen",
        "0",
        "1920x1080x24",
        "-nolisten",
        "tcp",
        pass_fds=(w,),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    os.close(w)
    with os.fdopen(r) as f:
        # Xvfb writes the display number once ready; read it off the loop.
        num = (await asyncio.to_thread(f.readline)).strip()
    try:
        yield f":{num}" if num else None
    finally:
        if proc.returncode is None:
            proc.terminate()
        await proc.wait()


async def open_context(p: Playwright, opts: SearchOptions, display: str | None) -> BrowserContext:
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
    locale = browser_locale(opts.lang, normalize_country(opts.country) if opts.country else None)
    kwargs = {"channel": channel, "headless": headless, "env": env}
    if opts.profile:
        # A persistent profile keeps consent + CAPTCHA cookies between runs.
        opts.profile.mkdir(parents=True, exist_ok=True)
        ctx = await p.chromium.launch_persistent_context(str(opts.profile), no_viewport=True, locale=locale, **kwargs)
    else:
        browser = await p.chromium.launch(**kwargs)
        ctx = await browser.new_context(no_viewport=True, locale=locale)
    ctx.set_default_navigation_timeout(opts.timeout * 1000)
    return ctx


async def search(query: str, options: SearchOptions | None = None) -> list[Result]:
    """Run a Google search and return its organic results."""
    opts = options or SearchOptions()
    if opts.headful and opts.headless:
        raise ValueError("headful and headless are mutually exclusive")
    pages = MAX_PAGES if opts.max_results is not None else opts.pages
    results: list[Result] = []
    seen: set[str] = set()
    resolve_state = ResolveState()
    async with AsyncExitStack() as stack:
        display = None
        if not opts.headful and not opts.headless:
            display = await stack.enter_async_context(virtual_display())
            if display is None:
                log.warning(
                    "Xvfb unavailable, falling back to headless (likely CAPTCHA). "
                    "Install it with: sudo apt install xvfb"
                )
        p = await stack.enter_async_context(async_playwright())
        ctx = await open_context(p, opts, display)
        try:
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            for page_no in range(pages):
                remaining = None if opts.max_results is None else opts.max_results - len(results)
                if remaining is not None and remaining <= 0:
                    break
                if page_no:
                    await asyncio.sleep(random.uniform(*opts.delay))
                url = build_url(query, page_no * RESULTS_PER_PAGE, opts)
                log.info("fetching page %d: %s", page_no + 1, url)
                # `limit` avoids resolving redirects we'd throw away; if dedup
                # leaves us short, the next page tops it up.
                scraped = await scrape_page(page, url, opts, limit=remaining, state=resolve_state)
                new = [r for r in scraped if r.link not in seen]
                log.info("page %d: %d new results", page_no + 1, len(new))
                if not new:
                    break
                for r in new:
                    seen.add(r.link)
                    results.append(r)
        finally:
            await ctx.close()
    return results


def search_sync(query: str, options: SearchOptions | None = None) -> list[Result]:
    """Blocking wrapper around :func:`search` for code without an event loop."""
    return asyncio.run(search(query, options))
