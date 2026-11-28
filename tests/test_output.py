import csv
import io
import json

import pytest

from serpwright.cli import render_output
from serpwright.cli import write_output
from serpwright.scraper import RESULT_FIELDS


def test_json(sample_results):
    rows = json.loads(render_output(sample_results, "json", RESULT_FIELDS))
    assert rows[0]["description"] == 'Says "hello" — and ünïcode'
    assert list(rows[0]) == RESULT_FIELDS


def test_json_is_not_ascii_escaped(sample_results):
    assert "ünïcode" in render_output(sample_results, "json", RESULT_FIELDS)


def test_jsonl(sample_results):
    lines = render_output(sample_results, "jsonl", ["link"]).splitlines()
    assert [json.loads(line) for line in lines] == [
        {"link": "https://one.example/docs"},
        {"link": "https://two.example/"},
    ]


def test_csv_quotes_and_field_order(sample_results):
    text = render_output(sample_results, "csv", ["title", "link"])
    rows = list(csv.reader(io.StringIO(text)))
    assert rows[0] == ["title", "link"]
    assert rows[1] == ["First, with a comma", "https://one.example/docs"]


@pytest.mark.parametrize("fmt", ["json", "jsonl", "csv"])
def test_empty_results(fmt):
    text = render_output([], fmt, RESULT_FIELDS)
    expected = {"json": "[]\n", "jsonl": "", "csv": ",".join(RESULT_FIELDS) + "\r\n"}
    assert text == expected[fmt]


async def test_write_output_to_file_keeps_crlf(tmp_path, sample_results):
    path = tmp_path / "out.csv"
    text = render_output(sample_results, "csv", RESULT_FIELDS)
    await write_output(text, path)
    assert path.read_bytes() == text.encode("utf-8")
    assert b"\r\n" in path.read_bytes()


async def test_write_output_to_stdout(capsys):
    await write_output("hello\n", None)
    assert capsys.readouterr().out == "hello\n"
