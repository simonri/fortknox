"""The lib/errors mappers on Object.prototype keys, against Node (errors_proto_*.expected.json.gz, recorded by
docs/port/tools/parity/record_platform_errors.py from the *Raw exports of errors_oracle.ts).

A TS `Record<string, T>` lookup on a plain object answers Object.prototype's members for keys such as 'constructor'
or 'toString'. PLAN §1 decision 1 keeps those quirks (DECISIONS 2026-11-15, platform.api.04 prototype keys), so every
case here equals Node except the ones RULINGS 2026-11-15 ruling 5 exempts:

- getBankConnectionErrorMessage's BANK_CONNECTION_ERROR_MAP lookup (`js_record_get`, the String() of the member),
  refusal.ts SWEDISH_TYPE, and the TypeError getErrorMessage throws for a null `issues`/`errors` entry or a
  non-array `issue.path`.
- `POSTGRES_ERROR_MAP[obj.code]` for a prototype key: getErrorMessage returns undefined (UNDEFINED), and
  getStructuredError's message_sv is undefined with it (a key to_dict leaves out, as JSON.stringify does).
- `MAPPED_REFUSALS[constraint]` for a constraint named after a prototype key: a refusal whose code, register,
  message_sv, message_en and remediation are undefined, through getStructuredError (message_sv from the 23503 floor)
  and errorResponse (an INTERNAL_ERROR entry under an undefined code).
- Ruling 5 (has_error_entry is an own-key lookup): an Error whose code is a prototype key passes hasErrorEntry in
  the TS, which answers its message through the structured branch. The port's has_error_entry answers False, so the
  Error takes the unregistered-code path, which ends at the POSTGRES_ERROR_MAP step above: UNDEFINED.
"""

import json
from typing import Any

import pytest
from api.common.error_messages import get_bank_connection_error_message, get_error_message
from api.common.errors import error_response, get_structured_error
from api.common.foreign_key_refusal import foreign_key_refusal
from api.common.js_error import _OBJECT_PROTOTYPE_STRINGS, UNDEFINED, error_with, js_record_get
from api.common.refusal import zod_error_field_issues
from api.common.zod import ZodIssue, ZodValidationError
from api.tests.parity.conftest import Throws, load_parity
from api.tests.port_manifest import behind_pin

_JS_UNDEFINED = {"str": "undefined", "type": "undefined"}
_PROTO_KEYS = frozenset(_OBJECT_PROTOTYPE_STRINGS)


def _revive(value: Any) -> Any:
  if isinstance(value, dict) and "$error" in value:
    props = {k: v for k, v in value.items() if k != "$error"}
    return error_with(str(value["$error"]), **props)
  return value


def _proto_code(value: Any) -> bool:
  return isinstance(value, dict) and value.get("code") in _PROTO_KEYS


def _refused_prototype_constraint(value: Any) -> bool:
  """A 23503 refused delete whose constraint is named after a prototype key (directly, nested or as an Error)."""
  inner = value.get("error") if isinstance(value, dict) and isinstance(value.get("error"), dict) else value
  message = inner.get("$error", inner.get("message")) if isinstance(inner, dict) else None
  return isinstance(message, str) and any(f'constraint "{key}"' in message for key in _PROTO_KEYS)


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
  assert len(fixture.cases) == 198
  kinds = {"string": 0, "throws": 0, "undefined": 0, "ruling_5": 0, "refused_prototype_constraint": 0}
  for case in fixture.cases:
    value, options = case.args
    locale = options.get("locale", "sv")
    if isinstance(case.result, Throws):
      with pytest.raises(TypeError):
        get_error_message(_revive(value), locale=locale)
      kinds["throws"] += 1
      continue
    got = get_error_message(_revive(value), locale=locale)
    if isinstance(value, dict) and "$error" in value and _proto_code(value):
      # Ruling 5: the TS answers the Error's message through its structured branch; the port's has_error_entry is
      # False, and the unregistered-code path ends at the POSTGRES_ERROR_MAP step, which is undefined for the key.
      assert case.result["str"] == value["$error"], case.args
      assert got is UNDEFINED, case.args
      kinds["ruling_5"] += 1
      continue
    if case.result["type"] == "undefined":
      # POSTGRES_ERROR_MAP[obj.code] is the prototype member; pick() reads undefined off it.
      assert _proto_code(value), case.args
      assert got is UNDEFINED, case.args
      kinds["undefined"] += 1
      continue
    assert got == case.result["str"], case.args
    kinds["refused_prototype_constraint" if _refused_prototype_constraint(value) else "string"] += 1
  assert kinds == {"string": 38, "throws": 16, "undefined": 48, "ruling_5": 24, "refused_prototype_constraint": 72}


def test_get_structured_error_prototype_keys_and_null_entries() -> None:
  fixture = load_parity("platform/errors_proto_structured.expected.json.gz")
  assert len(fixture.cases) == 99
  undefined_message_sv = 0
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
    if "$error" in value and _proto_code(value):
      # Ruling 5, as in get_error_message above: the TS's message_sv is the Error's message, the port's undefined.
      assert expected.pop("message_sv") == value["$error"], case.args
      expected["message_sv"] = _JS_UNDEFINED
    # An undefined field is a key JSON.stringify drops; to_dict leaves it out.
    expected = {key: v for key, v in expected.items() if v != _JS_UNDEFINED}
    if "message_sv" not in expected:
      undefined_message_sv += 1
    if _refused_prototype_constraint(value):
      assert set(expected) == {"message_en", "message_sv"}, case.args
    remediation = expected.get("remediation")
    if isinstance(remediation, dict) and remediation.get("type") == "object":
      # Recorded as typeof plus String(); the port's remediation is the dict itself.
      assert isinstance(got.get("remediation"), dict), case.args
      expected["remediation"] = got["remediation"]
    assert got == expected, case.args
  # 24 plain objects with a prototype-key code (POSTGRES_ERROR_MAP) and 12 Errors under ruling 5.
  assert undefined_message_sv == 36


@behind_pin("files", "src/lib/errors/structured-errors.ts", "the INTERNAL_ERROR sentences arrive with error_registry.py at the pin")
def test_error_response_refused_delete_on_prototype_constraint_names() -> None:
  fixture = load_parity("platform/errors_proto_error_response.expected.json.gz")
  assert len(fixture.cases) == 39
  for case in fixture.cases:
    (value,) = case.args
    response = error_response(_revive(value))
    assert response.status_code == case.result["status"], case.args
    assert json.loads(bytes(response.body)) == case.result["body"], case.args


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
      # MAPPED_REFUSALS[constraint] is the prototype member: every field read off it is undefined.
      for key in ("code", "register", "message_sv", "message_en", "remediation"):
        assert result[key] == _JS_UNDEFINED, (constraint, key)
        assert getattr(refusal, key) is UNDEFINED, (constraint, key)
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
