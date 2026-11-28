"""Command line: argument validation and end-to-end runs with search() stubbed."""

from __future__ import annotations

import json

import pytest

from serpwright import cli
from serpwright.cli import build_parser
from serpwright.cli import main
from serpwright.scraper import CaptchaError


def parse(*argv):
    return build_parser().parse_args(["query", *argv])


def test_defaults():
    args = parse()
    assert args.pages == 1
    assert args.max_results is None
    assert args.lang == "en"
    assert args.format == "json"
    assert args.resolve_concurrency == 1
    assert args.resolve is False  # redirect links kept by default
    assert (args.headful, args.headless) == (False, False)  # Xvfb mode


def test_locale_options_are_normalised():
    args = parse("-l", "pt_br", "-c", "GB", "-L", "fr,he,fr", "-C", "fr,gb")
    assert args.lang == "pt-BR"
    assert args.country == "uk"
    assert args.only_lang == ["fr", "iw"]  # deduplicated
    assert args.only_country == ["fr", "uk"]


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["-L", "xx"], "unsupported filter language"),
        (["-C", "fra"], "invalid country code"),
        (["-l", "english"], "invalid language code"),
        (["--fields", "link,bogus"], "unknown field(s) bogus"),
        (["-p", "0"], "must be >= 1"),
        (["-p", "2", "-n", "5"], "not allowed with argument"),
        (["--headful", "--headless"], "not allowed with argument"),
    ],
)
def test_invalid_arguments_exit_2(capsys, argv, message):
    with pytest.raises(SystemExit) as exc:
        parse(*argv)
    assert exc.value.code == 2
    assert message in capsys.readouterr().err


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["--delay", "5", "1"], "--delay needs"),
        (["--param", "novalue"], "--param expects KEY=VALUE"),
    ],
)
def test_main_validation_errors(capsys, argv, message):
    with pytest.raises(SystemExit) as exc:
        main(["query", *argv])
    assert exc.value.code == 2
    assert message in capsys.readouterr().err


def test_list_languages(capsys):
    with pytest.raises(SystemExit) as exc:
        parse("--list-languages")
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "fr     French" in out
    assert "iw     Hebrew" in out


@pytest.fixture
def fake_search(monkeypatch, sample_results):
    seen = {}

    async def fake(query, opts):
        seen["query"], seen["opts"] = query, opts
        return sample_results

    monkeypatch.setattr(cli, "search", fake)
    return seen


def test_main_writes_file(tmp_path, capsys, fake_search):
    out = tmp_path / "r.json"
    code = main(["my query", "-o", str(out), "-n", "5", "-L", "fr", "--param", "filter=0"])
    assert code == 0
    assert len(json.loads(out.read_text(encoding="utf-8"))) == 2
    assert f"2 results written to {out}" in capsys.readouterr().err
    opts = fake_search["opts"]
    assert fake_search["query"] == "my query"
    assert (opts.max_results, opts.only_languages, opts.extra_params) == (
        5,
        ["fr"],
        {"filter": "0"},
    )


def test_main_stdout_jsonl_with_fields(capsys, fake_search):
    assert main(["q", "-f", "jsonl", "--fields", "website_name", "-q"]) == 0
    captured = capsys.readouterr()
    assert captured.out.splitlines() == [
        '{"website_name": "Site One"}',
        '{"website_name": "two.example"}',
    ]
    assert captured.err == ""  # --quiet


def test_main_option_mapping(fake_search):
    main(
        [
            "q",
            "--resolve",
            "--no-profile",
            "--headless",
            "--safe",
            "--period",
            "day",
            "--delay",
            "1",
            "2",
            "--resolve-concurrency",
            "3",
            "--resolve-max-wait",
            "30",
            "-q",
        ]
    )
    opts = fake_search["opts"]
    assert opts.resolve_links is True
    assert opts.profile is None
    assert opts.headless is True
    assert opts.headful is False
    assert opts.safe is True
    assert opts.period == "day"
    assert opts.delay == (1.0, 2.0)
    assert opts.resolve_concurrency == 3
    assert opts.resolve_max_wait == 30.0


def test_main_no_results_exit_1(monkeypatch, capsys):
    async def empty(query, opts):
        return []

    monkeypatch.setattr(cli, "search", empty)
    assert main(["q"]) == 1
    assert capsys.readouterr().out == "[]\n"


def test_main_captcha_exit_3(monkeypatch, caplog):
    async def blocked(query, opts):
        raise CaptchaError("Google returned a CAPTCHA.")

    monkeypatch.setattr(cli, "search", blocked)
    assert main(["q"]) == 3
    assert "CAPTCHA" in caplog.text
