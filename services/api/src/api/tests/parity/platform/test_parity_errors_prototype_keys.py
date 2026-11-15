"""The lib/errors mappers on Object.prototype keys, against Node (errors_proto_*.expected.json.gz, recorded by
docs/port/tools/parity/record_platform_errors.py from the *Raw exports of errors_oracle.ts).

A TS `Record<string, T>` lookup on a plain object answers Object.prototype's members for keys such as 'constructor'
or 'toString'. PLAN §1 decision 1 keeps those quirks; each case here is either ported (equal to Node) or one of the
deviations DECISIONS.md records (2026-11-15, platform.api.04 prototype keys), which the test pins explicitly:

- ported: getBankConnectionErrorMessage's BANK_CONNECTION_ERROR_MAP lookup (`js_record_get`, the String() of the
  member), refusal.ts SWEDISH_TYPE, and the TypeError getErrorMessage throws for a null `issues`/`errors` entry or a
  non-array `issue.path`.
- recorded deviation (b): `POSTGRES_ERROR_MAP[obj.code]` for a prototype key makes getErrorMessage return undefined
  (getStructuredError's message_sv with it); the port falls through to the generic fallback.
- recorded deviation (d): MAPPED_REFUSALS[constraint] for a constraint named after a prototype key gives a refusal
  whose code/sv/en/register/remediation are undefined; the port reads it as unmapped (RECORD_STILL_REFERENCED).
- RULINGS 2026-11-15 ruling 5: an Error whose code is a prototype key passes hasErrorEntry in the TS; the port's
  has_error_entry answers False.
"""

from typing import Any

import pytest
from api.common.error_messages import get_bank_connection_error_message, get_error_message
from api.common.errors import get_structured_error
from api.common.foreign_key_refusal import foreign_key_refusal
from api.common.js_error import _OBJECT_PROTOTYPE_STRINGS, error_with, js_record_get
from api.common.refusal import zod_error_field_issues
from api.common.zod import ZodIssue, ZodValidationError
from api.tests.parity.conftest import Throws, load_parity

_GENERIC = {"sv": "Något gick fel. Försök igen.", "en": "Something went wrong. Please try again."}
_PROTO_KEYS = frozenset(_OBJECT_PROTOTYPE_STRINGS)


def _revive(value: Any) -> Any:
  if isinstance(value, dict) and "$error" in value:
    props = {k: v for k, v in value.items() if k != "$error"}
    return error_with(str(value["$error"]), **props)
  return value


def _proto_code(value: Any) -> bool:
  return isinstance(value, dict) and value.get("code") in _PROTO_KEYS


def test_record_get_matches_node_and_covers_every_prototype_key() -> None:
  fixture = load_parity("platform/errors_proto_record_get.expected.json.gz")
  recorded = {c.args[0] for c in fixture.cases if c.result["type"] != "undefined"}
  assert recorded == _PROTO_KEYS
  for case in fixture.cases:
    got = js_record_get({}, case.args[0])
    if case.result["type"] == "undefined":
      assert got is None, case.args
    else:
      assert got == case.result["str"], case.args


def test_bank_connection_prototype_keys_match_node() -> None:
  fixture = load_parity("platform/errors_proto_bank_connection.expected.json.gz")
  assert len(fixture.cases) == 70
  for case in fixture.cases:
    assert get_bank_connection_error_message(*case.args) == case.result["str"], case.args


def test_get_error_message_prototype_keys_and_null_entries() -> None:
  fixture = load_parity("platform/errors_proto_message.expected.json.gz")
  assert len(fixture.cases) == 120
  kinds = {"ported": 0, "throws": 0, "deviation_b": 0, "ruling_5": 0}
  for case in fixture.cases:
    value, options = case.args
    locale = options.get("locale", "sv")
    if isinstance(case.result, Throws):
      with pytest.raises(TypeError):
        get_error_message(_revive(value), locale=locale)
      kinds["throws"] += 1
      continue
    got = get_error_message(_revive(value), locale=locale)
    if case.result["type"] == "undefined":
      # Deviation (b): the TS returns undefined, the port the generic fallback.
      assert _proto_code(value) and "$error" not in value, case.args
      assert got == _GENERIC[locale], case.args
      kinds["deviation_b"] += 1
    elif isinstance(value, dict) and "$error" in value and _proto_code(value):
      # Ruling 5: the TS reads the Error through its structured branch (hasErrorEntry is true for a prototype key)
      # and answers the message; the port's has_error_entry is False and it takes the plain fallback.
      assert case.result["str"] == value["$error"], case.args
      assert got == _GENERIC[locale], case.args
      kinds["ruling_5"] += 1
    else:
      assert got == case.result["str"], case.args
      kinds["ported"] += 1
  assert kinds == {"ported": 32, "throws": 16, "deviation_b": 48, "ruling_5": 24}


def test_get_structured_error_prototype_keys_and_null_entries() -> None:
  fixture = load_parity("platform/errors_proto_structured.expected.json.gz")
  assert len(fixture.cases) == 60
  for case in fixture.cases:
    (value,) = case.args
    if isinstance(case.result, Throws):
      with pytest.raises(TypeError):
        get_structured_error(_revive(value))
      continue
    got = get_structured_error(_revive(value)).to_dict()
    expected = dict(case.result)
    assert expected.pop("retryable") == {"str": "false", "type": "boolean"}
    assert got.pop("retryable") is False
    if isinstance(expected["message_sv"], dict):
      # Deviation (b): getErrorMessage's undefined becomes message_sv; the port has the generic sentence.
      assert expected["message_sv"] == {"str": "undefined", "type": "undefined"} and _proto_code(value), case.args
      expected["message_sv"] = _GENERIC["sv"]
    elif "$error" in value and _proto_code(value):
      # Ruling 5, as in get_error_message above.
      assert expected["message_sv"] == value["$error"]
      expected["message_sv"] = _GENERIC["sv"]
    assert got == expected, case.args


def test_foreign_key_refusal_prototype_constraint_names() -> None:
  fixture = load_parity("platform/errors_proto_fk_refusal.expected.json.gz")
  assert len(fixture.cases) == 13
  for case in fixture.cases:
    (value,) = case.args
    refusal = foreign_key_refusal(value)
    assert refusal is not None
    constraint = value["message"].split('constraint "')[1].split('"')[0]
    result = case.result
    assert result["referencedBy"] == {"str": "child_t", "type": "string"}
    assert refusal.referenced_by == "child_t"
    if constraint in _PROTO_KEYS:
      # Deviation (d): every mapped field is undefined in the TS; the port reads the constraint as unmapped.
      for key in ("code", "register", "message_sv", "message_en", "remediation"):
        assert result[key] == {"str": "undefined", "type": "undefined"}, (constraint, key)
    else:
      assert result["code"]["str"] == "RECORD_STILL_REFERENCED"
      assert result["message_en"]["str"] == refusal.message_en
    assert refusal.code == "RECORD_STILL_REFERENCED"
    assert refusal.message_sv is None and refusal.register is None


def test_refusal_swedish_type_matches_node() -> None:
  fixture = load_parity("platform/errors_proto_refusal.expected.json.gz")
  assert len(fixture.cases) == 21
  for case in fixture.cases:
    (expected_type,) = case.args
    issue = ZodIssue(
      code="invalid_type",
      path=["amount"],
      message=f"Invalid input: expected {expected_type}, received number",
      params={"expected": expected_type},
    )
    got = [{"field": f.field, "en": f.en, "sv": f.sv} for f in zod_error_field_issues(ZodValidationError([issue]))]
    assert got == case.result, case.args
