"""Command-line interface: ``serpwright "query" [options]``."""

from __future__ import annotations

import argparse
import asyncio
import csv
import io
import json
import logging
import sys
from dataclasses import asdict
from pathlib import Path

import aiofiles

from serpwright import __version__
from serpwright.locales import LANGUAGES
from serpwright.locales import normalize_country
from serpwright.locales import normalize_hl
from serpwright.locales import normalize_lr_language
from serpwright.scraper import DEFAULT_PROFILE
from serpwright.scraper import PERIODS
from serpwright.scraper import RESULT_FIELDS
from serpwright.scraper import CaptchaError
from serpwright.scraper import Result
from serpwright.scraper import SearchOptions
from serpwright.scraper import search

EXAMPLES = """\
examples:
  serpwright "best python web frameworks" --pages 2 -o results.json
  serpwright "site:github.com playwright" -n 25 -f csv -o out.csv
  serpwright "rust async" --period week --country us --fields link,title
  serpwright "recette crêpes" -l fr -c fr --only-lang fr --only-country fr,be
  serpwright "query" --headful          # visible browser; solve CAPTCHAs by hand

exit codes: 0 results found, 1 no results, 2 bad arguments, 3 CAPTCHA, 130 interrupted
"""


def _fields(value: str) -> list[str]:
    fields = [f.strip() for f in value.split(",") if f.strip()]
    bad = [f for f in fields if f not in RESULT_FIELDS]
    if bad or not fields:
        raise argparse.ArgumentTypeError(
            f"unknown field(s) {', '.join(bad) or '(none)'}; choose from {','.join(RESULT_FIELDS)}"
        )
    return fields


def _arg(normalize):
    """Wrap a locales.normalize_* function as an argparse type."""

    def convert(value: str) -> str:
        try:
            return normalize(value)
        except ValueError as e:
            raise argparse.ArgumentTypeError(str(e)) from None

    return convert


def _list(normalize):
    """Comma-separated list version of _arg()."""
    one = _arg(normalize)

    def convert(value: str) -> list[str]:
        items = [one(v) for v in value.split(",") if v.strip()]
        if not items:
            raise argparse.ArgumentTypeError("expected at least one code")
        return list(dict.fromkeys(items))  # dedupe, keep order

    return convert


class _ListLanguages(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        for code, name in sorted(LANGUAGES.items(), key=lambda kv: kv[1]):
            print(f"{code:6} {name}")
        parser.exit()


def _positive_int(value: str) -> int:
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return n


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="serpwright",
        description="Scrape organic Google search results (link, title, description, website name, favicon URL).",
        epilog=EXAMPLES,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("query", help="search query (Google operators like site: work)")
    ap.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")

    g = ap.add_argument_group("results")
    lim = g.add_mutually_exclusive_group()
    lim.add_argument(
        "-p",
        "--pages",
        type=_positive_int,
        default=1,
        help="result pages to fetch, ~10 results each (default: 1)",
    )
    lim.add_argument(
        "-n",
        "--max-results",
        type=_positive_int,
        metavar="N",
        help="fetch pages until N results are collected",
    )
    g = ap.add_argument_group(
        "language and country",
        "--lang/--country only bias results (Google's hl/gl); --only-lang/--only-country\n"
        "filter them strictly (lr/cr) and accept comma-separated lists.",
    )
    g.add_argument(
        "-l",
        "--lang",
        type=_arg(normalize_hl),
        default="en",
        metavar="CODE",
        help="interface language, e.g. en, fr, pt-BR (default: en)",
    )
    g.add_argument(
        "-c",
        "--country",
        type=_arg(normalize_country),
        metavar="CODE",
        help="search as if from this country, e.g. us, fr, de",
    )
    g.add_argument(
        "-L",
        "--only-lang",
        type=_list(normalize_lr_language),
        default=[],
        metavar="CODES",
        help="only pages in these languages, e.g. fr or fr,en (see --list-languages)",
    )
    g.add_argument(
        "-C",
        "--only-country",
        type=_list(normalize_country),
        default=[],
        metavar="CODES",
        help="only pages from these countries, e.g. fr or fr,be,ch",
    )
    g.add_argument(
        "--list-languages",
        action=_ListLanguages,
        nargs=0,
        help="list the languages accepted by --only-lang and exit",
    )

    g = ap.add_argument_group("filters")
    g.add_argument(
        "--period",
        choices=list(PERIODS),
        help="only results from the past hour/day/...",
    )
    g.add_argument("--safe", action="store_true", help="enable SafeSearch")
    g.add_argument(
        "--param",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="extra Google URL parameter (repeatable), e.g. --param filter=0",
    )

    g = ap.add_argument_group("output")
    g.add_argument(
        "-f",
        "--format",
        choices=["json", "jsonl", "csv"],
        default="json",
        help="output format (default: json)",
    )
    g.add_argument("-o", "--output", type=Path, help="output file (default: stdout)")
    g.add_argument(
        "--fields",
        type=_fields,
        default=RESULT_FIELDS,
        metavar="LIST",
        help=f"comma-separated fields to output (default: {','.join(RESULT_FIELDS)})",
    )
    g.add_argument(
        "--resolve",
        action="store_true",
        help="resolve Google's /goto redirect links to the real URLs (slow: "
        "Google rate-limits the lookups; default: keep the redirect links)",
    )
    g.add_argument("-q", "--quiet", action="store_true", help="only print errors")
    g.add_argument(
        "-v",
        "--verbose",
        action="count",
        default=0,
        help="log progress (-vv for debug)",
    )

    g = ap.add_argument_group(
        "browser",
        "By default the browser runs headed on an invisible Xvfb display: no window,\n"
        "and less likely than headless mode to get a CAPTCHA.",
    )
    mode = g.add_mutually_exclusive_group()
    mode.add_argument(
        "--headful",
        action="store_true",
        help="show the browser window (lets you solve CAPTCHAs)",
    )
    mode.add_argument(
        "--headless",
        action="store_true",
        help="use Chromium's real headless mode, no Xvfb needed (often CAPTCHA'd)",
    )
    g.add_argument(
        "--chrome",
        action="store_true",
        help="use installed Google Chrome instead of bundled Chromium (least detectable)",
    )
    g.add_argument(
        "--profile-dir",
        type=Path,
        default=DEFAULT_PROFILE,
        help=f"browser profile keeping cookies between runs (default: {DEFAULT_PROFILE})",
    )
    g.add_argument("--no-profile", action="store_true", help="use a throwaway profile")

    g = ap.add_argument_group("timing")
    g.add_argument(
        "--delay",
        type=float,
        nargs=2,
        default=(2.0, 5.0),
        metavar=("MIN", "MAX"),
        help="random pause between pages in seconds (default: 2 5)",
    )
    g.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        metavar="SECONDS",
        help="page load timeout (default: 30)",
    )
    g.add_argument(
        "--resolve-retries",
        type=_positive_int,
        default=4,
        metavar="N",
        help="rate-limit pages to wait through per redirect link (default: 4)",
    )
    g.add_argument(
        "--resolve-max-wait",
        type=float,
        default=15.0,
        metavar="SECONDS",
        help="with --resolve: longest rate-limit wait to sit through; past it, keep the "
        "redirect links for the rest of the run (default: 15)",
    )
    g.add_argument(
        "--resolve-concurrency",
        type=_positive_int,
        default=1,
        metavar="N",
        help="redirect links to resolve in parallel (default: 1)",
    )
    g.add_argument(
        "--captcha-wait",
        type=_positive_int,
        default=180,
        metavar="SECONDS",
        help="time to solve a CAPTCHA by hand with --headful (default: 180)",
    )
    return ap


def render_output(results: list[Result], fmt: str, fields: list[str]) -> str:
    """Serialise results as JSON, JSON Lines or CSV, keeping only `fields`."""
    rows = [{k: v for k, v in asdict(r).items() if k in fields} for r in results]
    if fmt == "csv":
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)
        return buf.getvalue()
    if fmt == "jsonl":
        return "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    return json.dumps(rows, ensure_ascii=False, indent=2) + "\n"


async def write_output(text: str, path: Path | None) -> None:
    """Write `text` to `path` without blocking the event loop, or to stdout."""
    if path is None:
        sys.stdout.write(text)
        sys.stdout.flush()
        return
    # newline="" keeps the csv module's \r\n line endings as they are.
    async with aiofiles.open(path, "w", encoding="utf-8", newline="") as fh:
        await fh.write(text)


async def run(query: str, opts: SearchOptions, args: argparse.Namespace) -> int:
    """Search, then write the output; returns the number of results."""
    results = await search(query, opts)
    await write_output(render_output(results, args.format, args.fields), args.output)
    return len(results)


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)

    if args.delay[0] < 0 or args.delay[0] > args.delay[1]:
        ap.error("--delay needs 0 <= MIN <= MAX")
    extra = {}
    for kv in args.param:
        key, sep, value = kv.partition("=")
        if not sep or not key:
            ap.error(f"--param expects KEY=VALUE, got {kv!r}")
        extra[key] = value

    level = logging.ERROR if args.quiet else [logging.WARNING, logging.INFO, logging.DEBUG][min(args.verbose, 2)]
    logging.basicConfig(level=level, format="%(levelname)s: %(message)s")
    log = logging.getLogger("serpwright")

    opts = SearchOptions(
        pages=args.pages,
        max_results=args.max_results,
        lang=args.lang,
        country=args.country,
        only_languages=args.only_lang,
        only_countries=args.only_country,
        period=args.period,
        safe=args.safe,
        headful=args.headful,
        headless=args.headless,
        chrome=args.chrome,
        profile=None if args.no_profile else args.profile_dir,
        delay=tuple(args.delay),
        timeout=args.timeout,
        resolve_links=args.resolve,
        resolve_retries=args.resolve_retries,
        resolve_concurrency=args.resolve_concurrency,
        resolve_max_wait=args.resolve_max_wait,
        captcha_wait=args.captcha_wait,
        extra_params=extra,
    )

    try:
        count = asyncio.run(run(args.query, opts, args))
    except CaptchaError as e:
        log.error("%s", e)
        return 3
    except KeyboardInterrupt:
        log.error("interrupted")
        return 130

    if not args.quiet:
        print(
            f"{count} results" + (f" written to {args.output}" if args.output else ""),
            file=sys.stderr,
        )
    return 0 if count else 1


if __name__ == "__main__":
    sys.exit(main())
