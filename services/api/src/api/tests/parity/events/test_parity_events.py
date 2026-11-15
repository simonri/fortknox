"""Parity pins of events.api.01 (recorded by docs/port/tools/parity/record_events.py from events_oracle.ts):

- the owner-module values and classes the chunk copied as typed stubs (ruling 1): public_api's API_V1_VERSION,
  invoicing's QVALIA_PROVIDER and QvaliaApiError, auth's ApiKeyValidated and ApiKeyRefused (validateApiKey's success
  and refusal shapes) and ApiKeyMode (its literal values);
- `new URL(u).pathname + search`, the request target the pinned webhook transport sends.
"""

import dataclasses
import types
import typing
from decimal import Decimal
from typing import Any, get_args, get_origin
from uuid import UUID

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


_KINDS: dict[str, tuple[type, ...]] = {"string": (str, UUID), "number": (Decimal, int), "array": (list,)}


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


def _assert_dataclass_has_the_ts_shape(cls: type, expected: dict[str, Any]) -> None:
  fields = {f.name: f for f in dataclasses.fields(cls)}
  hints = typing.get_type_hints(cls)
  assert sorted(fields) == sorted(_snake(k) for k in expected)
  for key, shape in expected.items():
    name = _snake(key)
    annotation = hints[name]
    # Optional or nullable in the TS: the port takes None. Required and non-null: it does not.
    assert _admits_none(annotation) == (shape["optional"] or shape["nullable"]), key
    if shape["optional"]:
      assert fields[name].default is None, key
    allowed = tuple(t for kind in shape["kinds"] for t in _KINDS[kind])
    assert all(issubclass(t, allowed) for t in _kinds_of(annotation)), (key, annotation)


def test_api_key_validated_stub_has_the_ts_success_shape(parity_fixture) -> None:
  from api.auth.service import ApiKeyValidated

  _assert_dataclass_has_the_ts_shape(ApiKeyValidated, parity_fixture("events/api_key_validated.expected.json.gz").cases[0].result)


def test_api_key_refused_stub_has_the_ts_refusal_shape(parity_fixture) -> None:
  from api.auth.service import ApiKeyRefused

  expected = parity_fixture("events/api_key_refused.expected.json.gz").cases[0].result
  assert sorted(expected) == ["error", "status"]
  _assert_dataclass_has_the_ts_shape(ApiKeyRefused, expected)
  # `status` is a number the route compares with 429: an int here, never a float or Decimal.
  assert typing.get_type_hints(ApiKeyRefused)["status"] is int


def test_api_key_mode_stub_has_the_ts_literals(parity_fixture) -> None:
  from api.auth.service import ApiKeyMode, ApiKeyValidated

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
