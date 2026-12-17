"""Tests for dataset_issue.py.

    uv run --with pytest --with pyyaml pytest scripts/python/tests

The fixtures are issue bodies in the exact shape GitHub's issue forms write.
"""
import json
import pathlib
import sys
import urllib.error

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import dataset_issue as d  # noqa: E402

FIXTURES = pathlib.Path(__file__).parent / "fixtures"
SCHEMA = json.loads(d.SCHEMA.read_text())
UPDATE = d.form_fields(d.FORMS["update"])
ADD = d.form_fields(d.FORMS["add"])
TODAY = "2026-12-16"

BUS_SHELTERS = {
    "slug": "bus-shelters",
    "title": "Bus Shelters",
    "category": ["Public Safety", "Transportation"],
    "modified": "2020-01-01",
    "resources": [
        {"name": "Bus Shelters (CSV)", "url": "https://example.org/a.csv",
         "format": "CSV"},
    ],
}


def body(name):
    return (FIXTURES / name).read_text()


def test_parse_update_skips_blank_answers():
    values = d.parse_body(body("update-valid.md"), UPDATE)
    assert values == {
        "slug": "bus-shelters",
        "modified": "2026-12-16",
        "resource_1_name": "Bus Shelters (ArcGIS item page)",
        "resource_1_url": "https://www.arcgis.com/home/item.html?id=c2dfc18b429049e5aa4e9afdbebd3c3f",
        "resource_1_format": "HTML",
        "resource_1_description": "Map preview and item details",
    }


def test_parse_multiple_choice_is_a_list():
    values = d.parse_body(body("update-bad-category.md"), UPDATE)
    assert values["category"] == ["Food", "Farms"]


def test_parse_add_with_two_resources():
    values = d.parse_body(body("add-valid.md"), ADD)
    assert values["title"] == "Indego Bike Share Live Station Status (GBFS)"
    assert values["resource_2_format"] == "JSON"
    assert "resource_3_name" not in values
    assert "slug" not in values


def test_heading_inside_a_description_stays_in_the_description():
    text = body("add-valid.md").replace(
        "updated every minute.",
        "updated every minute.\n\n### Fields\n\n- station_id")
    values = d.parse_body(text, ADD)
    assert values["notes"].endswith("### Fields\n\n- station_id")
    assert values["organization"] == "City of Philadelphia"


def test_parse_handles_crlf_and_missing_body():
    text = body("update-valid.md").replace("\n", "\r\n")
    assert d.parse_body(text, UPDATE)["slug"] == "bus-shelters"
    assert d.parse_body(None, UPDATE) == {}


def test_update_adds_a_new_resource_and_keeps_the_others():
    values = d.parse_body(body("update-valid.md"), UPDATE)
    patch, errors = d.build_update(values, BUS_SHELTERS, TODAY)
    assert errors == []
    assert patch["modified"] == "2026-12-16"
    assert patch["metadata_modified"] == TODAY
    assert patch["resources"][0] == BUS_SHELTERS["resources"][0]
    assert patch["resources"][1]["name"] == "Bus Shelters (ArcGIS item page)"
    assert set(patch) == {"slug", "modified", "resources", "metadata_modified"}


def test_update_changes_a_resource_matched_by_name():
    values = {"resource_1_name": "bus shelters (csv)",
              "resource_1_url": "https://example.org/b.csv"}
    patch, errors = d.build_update(values, BUS_SHELTERS, TODAY)
    assert errors == []
    assert patch["resources"] == [{"name": "Bus Shelters (CSV)",
                                   "url": "https://example.org/b.csv",
                                   "format": "CSV"}]


def test_update_new_resource_needs_url_and_format():
    patch, errors = d.build_update({"resource_1_name": "New"}, BUS_SHELTERS,
                                   TODAY)
    assert [e.split(":")[0] for e in errors] == ["resource_1_url",
                                                  "resource_1_format"]


def test_update_with_nothing_to_change_is_an_error():
    patch, errors = d.build_update({"slug": "bus-shelters", "title": "Bus Shelters"},
                                   BUS_SHELTERS, TODAY)
    assert errors and "nothing to change" in errors[0]


def test_add_builds_a_full_record():
    values = d.parse_body(body("add-valid.md"), ADD)
    record, errors = d.build_add(values, TODAY)
    assert errors == []
    assert record["slug"] == "indego-bike-share-live-station-status-gbfs"
    assert record["schema"] == "philadelphia"
    assert record["body"] == ""
    assert len(record["resources"]) == 2
    assert "comment" not in record


def test_validation_issues_from_gitsheets_stderr():
    stderr = (
        "gitsheets: ValidationError: record failed JSON Schema validation\n"
        "  code:   validation_failed\n"
        '  issue:  category.1: "Farms" is not one of "Arts / Culture / History",'
        ' "Boundaries" or 12 other candidates (json-schema)\n'
        "  cause:  record failed JSON Schema validation\n")
    assert d.validation_issues(stderr) == [
        'category.1: "Farms" is not one of "Arts / Culture / History", '
        '"Boundaries" or 12 other candidates']


def test_allowed_values_hint_for_enums_only():
    hint = d.allowed_values_hint('category.1: "Farms" is not one of', SCHEMA)
    assert hint.startswith("category.1: allowed values are Arts / Culture")
    assert "Transportation" in hint
    fmt = d.allowed_values_hint('resources.0.format: "X" is not', SCHEMA)
    assert "GeoJSON" in fmt
    assert d.allowed_values_hint('resources.0.url: "x" does not match',
                                 SCHEMA) is None


def test_untrusted_text_cannot_escape_code_spans_or_fences():
    assert d.code("a|b`c\nd") == "`a\\|b'c d`"
    block = d.fenced(['slug: "```\n@someone"'])
    assert block.startswith("````text")
    assert block.endswith("````")


def test_private_addresses_are_not_fetched():
    def resolve(host, port):
        return [(None, None, None, None, ("169.254.169.254", port))]
    with pytest.raises(d.BlockedAddress):
        d.check_host("http://metadata.internal/", resolve)
    with pytest.raises(d.BlockedAddress):
        d.check_host("file:///etc/passwd", resolve)


class FakeResponse:
    def __init__(self, status, headers, url):
        self.status, self.headers, self._url = status, headers, url

    def geturl(self):
        return self._url


def test_check_url_falls_back_to_get_and_retries_once(monkeypatch):
    monkeypatch.setattr(d, "check_host", lambda url: None)
    calls = []

    def opener(url, method, user_agent):
        calls.append(method)
        if len(calls) < 3:
            raise urllib.error.URLError("timed out")
        if method == "HEAD":
            raise urllib.error.HTTPError(url, 405, "Method Not Allowed", {},
                                         None)
        return FakeResponse(206, {"Content-Type": "application/json; x=y",
                                  "Content-Range": "bytes 0-1023/2048"},
                            url + "?moved")

    result = d.check_url("https://example.org/x", "ua", opener,
                         sleep=lambda s: None)
    assert calls == ["HEAD", "GET", "HEAD", "GET"]
    assert result["ok"] and result["method"] == "GET"
    assert result["type"] == "application/json"
    assert result["size"] == 2048
    assert result["redirect"] == "https://example.org/x?moved"


def test_url_table_marks_failures_as_warnings():
    table = d.url_table([
        {"name": "A", "url": "https://a", "ok": True, "status": "200",
         "type": "text/csv", "size": 2048, "redirect": ""},
        {"name": "B", "url": "https://b", "ok": False, "status": "404",
         "note": "Not Found"},
    ])
    assert "`OK 200`" in table and "2.0 KB" in table
    assert "`Warning: 404 (Not Found)`" in table
