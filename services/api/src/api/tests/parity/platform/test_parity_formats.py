"""Platform format outputs against Node (fixtures from docs/port/tools/parity/record_platform_formats.py): JSON
printing (JSON.stringify of numbers, strings and re-serialized documents, with JSON.parse refusing NaN/Infinity),
decodeURIComponent, Content-Disposition building and reading, and the IP prefix truncation."""

from typing import Any

from api.common.content_disposition import content_disposition, content_disposition_filename, decode_uri_component
from api.common.ip import truncate_ip
from api.common.js_json import js_number, js_string, js_stringify, json_parse


def _as_double(args: list[Any]) -> list[Any]:
  # The recorded double comes back as Decimal (or int) holding its exact shortest digits.
  return [float(args[0])]


def _reserialize(text: str) -> str:
  return js_stringify(json_parse(text))


def test_js_number_matches_json_stringify(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("platform/js_number.expected.json.gz")
  assert len(fixture.cases) == 20_000
  assert_parity(js_number, fixture, args=_as_double)


def test_js_string_matches_json_stringify(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("platform/js_string.expected.json.gz")
  assert len(fixture.cases) == 5_000
  assert_parity(js_string, fixture)


def test_js_stringify_of_json_parse_matches_node(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("platform/js_reserialize.expected.json.gz")
  assert len(fixture.cases) == 5_000
  assert_parity(_reserialize, fixture)


def test_decode_uri_component_matches_node(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("platform/decode_uri_component.expected.json.gz")
  assert len(fixture.cases) == 5_000
  assert_parity(decode_uri_component, fixture)


def test_content_disposition_matches_ts(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("platform/content_disposition.expected.json.gz")
  assert len(fixture.cases) == 3_000
  assert_parity(content_disposition, fixture)


def test_content_disposition_filename_matches_ts(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("platform/content_disposition_filename.expected.json.gz")
  assert len(fixture.cases) == 3_000
  assert_parity(content_disposition_filename, fixture)


def test_truncate_ip_matches_ts(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("platform/truncate_ip.expected.json.gz")
  assert len(fixture.cases) == 5_000
  assert_parity(truncate_ip, fixture)
