"""Parity pins of events.api.01 (recorded by docs/port/tools/parity/record_events.py from events_oracle.ts):

- the owner-module values and classes the chunk copied as typed stubs (ruling 1): public_api's API_V1_VERSION,
  invoicing's QVALIA_PROVIDER and QvaliaApiError, and validateApiKey's success and refusal shapes and ApiKeyMode's
  literal values, now held against the auth port's api.api_keys.service ApiKeyAuth, ApiKeyError and ApiKeyMode;
- `new URL(u).pathname + search`, the request target the pinned webhook transport sends;
- WEBHOOK_VERIFICATION_RESPONSE_FIELDS, the zod field set of every v1 webhook read, against
  api.webhooks.verification.WebhookVerificationResponseFields: its keys in order, the status enum, and what each
  field accepts and parses to.
"""

import dataclasses
import types
import typing
from decimal import Decimal
from typing import Any, get_args, get_origin
from uuid import UUID

from api.api_keys.service import ApiKeyRateLimit, ApiKeyServiceAccount
from api.common.whatwg_url import url_pathname, url_search


def _snake(name: str) -> str:
  return "".join("_" + ch.lower() if ch.isupper() else ch for ch in name)


def test_owner_values_match_the_ts(parity_fixture) -> None:
  from api.invoices import service as invoices
  from api.public_v1 import service as public_v1

  expected = parity_fixture("events/owner_values.expected.json.gz").cases[0].result
  assert {"API_V1_VERSION": public_v1.API_V1_VERSION, "QVALIA_PROVIDER": invoices.QVALIA_PROVIDER} == expected


def test_qvalia_api_error_stub_carries_what_the_ts_error_carries(parity_fixture) -> None:
  from api.invoices.service import QvaliaApiError

  fixture = parity_fixture("events/qvalia_api_error.expected.json.gz")
  assert len(fixture.cases) == 24
  for case in fixture.cases:
    kind, message, *rest = case.args
    options = rest[0] if rest else {}
    error = QvaliaApiError(kind, message, http_status=options.get("httpStatus"), detail=options.get("detail"))
    ported = {
      "isError": isinstance(error, Exception),
      "name": type(error).__name__,
      "message": str(error),
      "kind": error.kind,
      "httpStatus": error.http_status,
      "detail": error.detail,
    }
    assert ported == case.result, case.args


_KINDS: dict[str, tuple[type, ...]] = {
  "string": (str, UUID),
  "number": (Decimal, int),
  "array": (list,),
  # The named interfaces of validateApiKey's members (f55bc8614), each a dataclass of the auth port.
  "ApiKeyServiceAccount": (ApiKeyServiceAccount,),
  "ApiKeyRateLimit": (ApiKeyRateLimit,),
}


def _admits_none(annotation: Any) -> bool:
  return isinstance(annotation, types.UnionType | typing._UnionGenericAlias) and type(None) in get_args(annotation)  # type: ignore[attr-defined]


def _kinds_of(annotation: Any) -> set[type]:
  members = get_args(annotation) if _admits_none(annotation) else (annotation,)
  out: set[type] = set()
  for member in members:
    if member is type(None):
      continue
    member = getattr(member, "__value__", member)  # a `type X = Literal[...]` alias
    origin = get_origin(member)
    if origin is typing.Literal:
      out.update(type(v) for v in get_args(member))
    else:
      out.add(origin or member)
  return out


def _assert_dataclass_has_the_ts_shape(cls: type, expected: dict[str, Any], *, optional_defaults: bool = True) -> None:
  """`optional_defaults`: a TS-optional field defaults to None. Off for a class only its own constructor builds, which
  spells every field out (the auth port's ApiKeyAuth)."""
  fields = {f.name: f for f in dataclasses.fields(cls)}
  hints = typing.get_type_hints(cls)
  assert sorted(fields) == sorted(_snake(k) for k in expected)
  for key, shape in expected.items():
    name = _snake(key)
    annotation = hints[name]
    # Optional or nullable in the TS: the port takes None. Required and non-null: it does not.
    assert _admits_none(annotation) == (shape["optional"] or shape["nullable"]), key
    if shape["optional"] and optional_defaults:
      assert fields[name].default is None, key
    allowed = tuple(t for kind in shape["kinds"] for t in _KINDS[kind])
    assert all(issubclass(t, allowed) for t in _kinds_of(annotation)), (key, annotation)


def test_api_key_auth_has_the_ts_success_shape(parity_fixture) -> None:
  from api.api_keys.service import ApiKeyAuth

  expected = parity_fixture("events/api_key_validated.expected.json.gz").cases[0].result
  _assert_dataclass_has_the_ts_shape(ApiKeyAuth, expected, optional_defaults=False)


def test_api_key_error_has_the_ts_refusal_shape(parity_fixture) -> None:
  from api.api_keys.service import ApiKeyError

  expected = parity_fixture("events/api_key_refused.expected.json.gz").cases[0].result
  assert sorted(expected) == ["code", "error", "rateLimit", "status"]
  _assert_dataclass_has_the_ts_shape(ApiKeyError, expected)
  # `status` is a number the route compares with 429: an int here, never a float or Decimal.
  assert typing.get_type_hints(ApiKeyError)["status"] is int


def test_api_key_mode_has_the_ts_literals(parity_fixture) -> None:
  from api.api_keys.service import ApiKeyAuth as ApiKeyValidated
  from api.api_keys.service import ApiKeyMode

  expected = parity_fixture("events/api_key_mode.expected.json.gz").cases[0].result
  assert sorted(get_args(ApiKeyMode.__value__)) == expected["ApiKeyMode"]
  mode = typing.get_type_hints(ApiKeyValidated)["mode"]
  assert sorted(get_args(mode.__value__)) == expected["mode"]


def test_url_pathname_and_search_match_new_url(parity_fixture) -> None:
  fixture = parity_fixture("events/url_path_search.expected.json.gz")
  assert len(fixture.cases) == 5030
  wrong = []
  for case in fixture.cases:
    (url,) = case.args
    ported = None if url_pathname(url) is None else [url_pathname(url), url_search(url)]
    if ported != case.result:
      wrong.append((url, case.result, ported))
  assert not wrong[:20], f"{len(wrong)} differ"


def _json_value(value: Any) -> Any:
  """A recorded probe as Python's json.loads hands it to a pydantic model: a number with a fraction is a float (the
  fixture loader read it as Decimal)."""
  if isinstance(value, Decimal):
    return float(value)
  if isinstance(value, list):
    return [_json_value(v) for v in value]
  if isinstance(value, dict):
    return {k: _json_value(v) for k, v in value.items()}
  return value


def test_webhook_verification_response_fields_match_the_zod_fields(parity_fixture) -> None:
  from api.tests.parity.conftest import UNDEFINED, parity_diff
  from api.webhooks.verification import (
    WEBHOOK_VERIFICATION_COLUMNS,
    WEBHOOK_VERIFICATION_STATUSES,
    WebhookVerificationResponseFields,
    WebhookVerificationStatus,
  )
  from pydantic import ValidationError

  fixture = parity_fixture("events/webhook_verification_response_fields.expected.json.gz")
  (case,) = fixture.cases
  (probes,) = case.args
  expected = case.result
  model = WebhookVerificationResponseFields

  # The key order is the order OpenAPI lists the properties in: the stored columns plus the derived status.
  assert list(model.model_fields) == expected["keys"]
  assert set(model.model_fields) == {*WEBHOOK_VERIFICATION_COLUMNS.split(", "), "verification_status"}
  assert list(get_args(WebhookVerificationStatus.__value__)) == list(WEBHOOK_VERIFICATION_STATUSES) == expected["statuses"]

  base = {
    "verification_status": "verified",
    "verified_at": "2026-10-01T10:00:00.000Z",
    "verification_grace_ends_at": None,
    "verification_attempts": 1,
    "verification_last_attempt_at": "2026-10-01T10:00:00.000Z",
    "verification_last_error": None,
    "verification_next_attempt_at": None,
  }
  model.model_validate(base)
  assert len(probes) == 22
  wrong: list[str] = []
  for key, results in expected["parses"].items():
    assert len(results) == len(probes), key
    for probe, result in zip(probes, results, strict=True):
      raw = {k: v for k, v in base.items() if k != key}
      if probe is not UNDEFINED:
        raw[key] = _json_value(probe)
      try:
        got: Any = {"ok": True, "value": getattr(model.model_validate(raw), key)}
      except ValidationError:
        got = {"ok": False}
      diffs = parity_diff(got, result)
      if diffs:
        wrong.append(f"{key} <- {probe!r}: {'; '.join(diffs)}")
  assert not wrong, "\n".join(wrong)

  # JS has one number type, so the 1.0 probe reached zod as 1 and the recording holds 1: the float is checked here.
  assert model.model_validate({**base, "verification_attempts": 1.0}).verification_attempts == 1
