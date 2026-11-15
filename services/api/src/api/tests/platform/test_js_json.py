"""api.common.js_json against what Node prints (no Accounted test file: the expected strings come from
`node -e 'console.log(JSON.stringify(x))'`)."""

import json
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

import pytest
from api.common.js_json import js_number, js_string, js_stringify, json_parse, to_js_value

# (Python value, JSON.stringify of the double JSON.parse makes of it)
NUMBERS = [
  (2**53, "9007199254740992"),
  (2**53 + 1, "9007199254740992"),
  (2**60, "1152921504606847000"),
  (123456789012345680000.0, "123456789012345680000"),
  (123456789012345678901234567890, "1.2345678901234568e+29"),
  (2**63, "9223372036854776000"),
  (10**400, "null"),
  (1e20, "100000000000000000000"),
  (1e21, "1e+21"),
  (-1e21, "-1e+21"),
  (-0.0, "0"),
  (1e-6, "0.000001"),
  (1e-7, "1e-7"),
  (5e-324, "5e-324"),
  (0.1, "0.1"),
  (1.5e300, "1.5e+300"),
  (1.0, "1"),
  (-42, "-42"),
]


class TestJsNumber:
  @pytest.mark.parametrize(("value", "expected"), NUMBERS)
  def test_prints_as_number_to_string(self, value: float, expected: str) -> None:
    assert js_number(value) == expected


class TestJsString:
  def test_escapes_a_lone_surrogate_in_ascii(self) -> None:
    text = js_string("\ud800a\udfffé\"\n")
    assert text == '"\\ud800a\\udfffé\\"\\n"'
    text.encode("utf-8")

  def test_keeps_a_surrogate_pair_as_its_character(self) -> None:
    assert js_string(json.loads('"\\ud83d\\ude00"')) == '"\U0001f600"'


class TestToJsValue:
  def test_converts_money_dates_and_ids_as_the_ts_saw_them(self) -> None:
    out = to_js_value(
      {
        "amount": Decimal("1.5"),
        "day": date(2024, 1, 1),
        "at": datetime(2024, 1, 1, 13, 0, 0, 123456, tzinfo=timezone(timedelta(hours=1))),
        "naive": datetime(2024, 1, 1, 12, 0),
        "id": UUID("00000000-0000-0000-0000-000000000001"),
        "rows": [(Decimal("100.00"),)],
      }
    )
    assert json.loads(js_stringify(out)) == {
      "amount": 1.5,
      "day": "2024-01-01",
      "at": "2024-01-01T12:00:00.123Z",
      "naive": "2024-01-01T12:00:00.000Z",
      "id": "00000000-0000-0000-0000-000000000001",
      "rows": [[100]],
    }
    assert js_stringify(to_js_value({"n": Decimal("100.00")})) == '{"n":100}'

  def test_leaves_json_values_alone(self) -> None:
    value = {"a": [1, "x", None, True]}
    assert to_js_value(value) == value

  def test_js_stringify_still_refuses_what_is_not_json(self) -> None:
    with pytest.raises(TypeError):
      js_stringify(Decimal("1.5"))
    assert to_js_value(datetime(2024, 1, 1, tzinfo=UTC)) == "2024-01-01T00:00:00.000Z"


class TestKeyOrder:
  def test_writes_array_index_keys_first_in_numeric_order(self) -> None:
    # node -e 'console.log(JSON.stringify({x:{"10":1,"9":2}}))'
    assert js_stringify({"x": {"10": 1, "9": 2}}) == '{"x":{"9":2,"10":1}}'

  def test_leaves_keys_that_are_not_array_indices_in_insertion_order(self) -> None:
    # node: JSON.stringify({x:{"10":1,"9":2,"a":3,"01":4,"4294967295":5,"4294967294":6,"-1":7}})
    value = {"x": {"10": 1, "9": 2, "a": 3, "01": 4, "4294967295": 5, "4294967294": 6, "-1": 7}}
    assert js_stringify(value) == '{"x":{"9":2,"10":1,"4294967294":6,"a":3,"01":4,"4294967295":5,"-1":7}}'


class TestJsonParse:
  @pytest.mark.parametrize("text", ["NaN", "Infinity", "-Infinity", '{"a": NaN}', "[1, Infinity]"])
  def test_refuses_the_non_json_constants(self, text: str) -> None:
    with pytest.raises(ValueError):
      json_parse(text)

  def test_decodes_body_bytes_as_fetch_does(self) -> None:
    assert json_parse(b'\xef\xbb\xbf{"a": "\xc3\xa5"}') == {"a": "\u00e5"}
    assert json_parse(b'"\xff"') == "\ufffd"


class TestHashRequestKeyOrder:
  def test_sorts_integer_like_keys_as_strings_as_canonical_json_does(self) -> None:
    # hashRequest({'10': 1, '9': 2, a: {'2': 0, '10': 1}}) in Node: canonicalJson sorts Object.keys() as strings,
    # so '10' precedes '9' there, unlike JSON.stringify's own order.
    from api.idempotency.service import hash_request

    assert hash_request({"10": 1, "9": 2, "a": {"2": 0, "10": 1}}) == "b202f866452c3b2d95d92a7d86e70fa33d97a7f2018f18bf13ce5473b77859ac"
