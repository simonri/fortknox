"""The lib/errors port against Node (fixtures from docs/port/tools/parity/record_platform_errors.py): the Swedish-text
heuristics over every registry message and generated text, getErrorMessage and getStructuredError over every
registered code in each envelope shape plus database errors, route bodies and thrown errors, foreignKeyRefusal, and
the bank-connection callback messages.

A recorded `{"$error": message, ...props}` is a thrown Error with own props; here it is an exception with those
attributes. The recording carries Accounted's branding: expected strings are rebranded as error_registry.py was.
"""

import re
from collections.abc import Callable
from decimal import Decimal
from typing import Any

from api.common.error_messages import (
  classify_bank_connection_denial,
  get_bank_connection_error_message,
  get_error_message,
  is_swedish_user_message,
  looks_like_user_facing_swedish,
)
from api.common.errors import get_structured_error
from api.common.foreign_key_refusal import foreign_key_refusal
from api.common.js_error import error_with


def _rebrand(value: Any) -> Any:
  if isinstance(value, str):
    return re.sub(r"Accounted(?!://)", "Fortknox", re.sub(r"\b([Aa])n Accounted(?!://)", r"\1 Fortknox", value))
  if isinstance(value, dict):
    return {k: _rebrand(v) for k, v in value.items()}
  if isinstance(value, list):
    return [_rebrand(v) for v in value]
  return value


# Registry texts brought to the f55bc8614 pin ahead of the registry's regeneration (platform.delta.06): the storage
# route's header token, ported early by platform.delta.01. The recording is at b0b481b9d, so its text for these codes
# is swapped for the pin's; the rest of each case is compared as recorded.
AT_PIN = {
  "Länken saknar sin signerade token.": "Anropet saknar sin signerade token. Skicka den i Authorization-headern.",
  "The link is missing its signed token.": "The request is missing its signed token. Send the headers returned next to the URL "
  + "(upload_headers, signed_url_headers, download_headers, original_url_headers): Authorization: Bearer <token>.",
}


def _at_pin(value: Any) -> Any:
  if isinstance(value, str):
    return AT_PIN.get(value, value)
  if isinstance(value, dict):
    return {k: _at_pin(v) for k, v in value.items()}
  if isinstance(value, list):
    return [_at_pin(v) for v in value]
  return value


def _revive(value: Any) -> Any:
  if isinstance(value, dict) and "$error" in value:
    props = {k: v for k, v in value.items() if k != "$error"}
    return error_with(str(value["$error"]), **props)
  return value


def _options(raw: dict[str, Any]) -> dict[str, Any]:
  out: dict[str, Any] = {}
  if "context" in raw:
    out["context"] = raw["context"]
  if "statusCode" in raw:
    out["status_code"] = int(raw["statusCode"])
  if "locale" in raw:
    out["locale"] = raw["locale"]
  return out


def _check(fixture: Any, fn: Callable[..., Any], assert_parity: Any) -> None:
  fixture.cases[:] = [type(c)(args=c.args, result=_at_pin(_rebrand(c.result))) for c in fixture.cases]
  assert_parity(fn, fixture)


# The strong words 'ange'/'anges' of get-error-message.ts at the f55bc8614 pin, ported early by platform.delta.03 (the
# validation summary keeps a schema's own 'Ange ...' message). The recording is at b0b481b9d: a text that scores only
# on them takes the pin's answer; drop this when platform.delta.05 re-records.
LOOKS_AT_PIN = {"Kundordern saknar kund. Ange en kund innan du fakturerar.": True}


def test_swedish_heuristics_match_ts(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("platform/errors_swedish.expected.json.gz")
  assert len(fixture.cases) == 5048
  fixture.cases[:] = [type(c)(args=c.args, result={**c.result, "looks": LOOKS_AT_PIN[c.args[0]]}) if c.args[0] in LOOKS_AT_PIN else c for c in fixture.cases]
  assert_parity(lambda text: {"user": is_swedish_user_message(text), "looks": looks_like_user_facing_swedish(text)}, fixture)


def test_get_error_message_matches_ts(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("platform/errors_message.expected.json.gz")
  assert len(fixture.cases) == 9785

  def call(value: Any, options: dict[str, Any]) -> str:
    if isinstance(value, Decimal):
      value = int(value)
    return get_error_message(_revive(value), **_options(options))

  _check(fixture, call, assert_parity)


def test_get_structured_error_matches_ts(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("platform/errors_structured.expected.json.gz")
  assert len(fixture.cases) == 6545
  _check(fixture, lambda value: get_structured_error(_revive(value)).to_dict(), assert_parity)


def test_foreign_key_refusal_matches_ts(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("platform/errors_fk_refusal.expected.json.gz")
  assert len(fixture.cases) == 77

  def call(value: Any) -> dict[str, Any] | None:
    refusal = foreign_key_refusal(_revive(value))
    if refusal is None:
      return None
    return {
      "code": refusal.code,
      "referencedBy": refusal.referenced_by,
      "register": refusal.register,
      "message_sv": refusal.message_sv,
      "message_en": refusal.message_en,
      "remediation": refusal.remediation,
    }

  _check(fixture, call, assert_parity)


def test_bank_connection_messages_match_ts(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("platform/errors_bank_connection.expected.json.gz")
  assert len(fixture.cases) == 170
  assert_parity(
    lambda code, description: {
      "message": get_bank_connection_error_message(code, description),
      "denial": classify_bank_connection_denial(code, description),
    },
    fixture,
  )


def test_the_registry_reads_a_fortknox_where_accounted_read_an_accounted() -> None:
  from api.common.error_registry import REGISTRY

  assert _rebrand("This is an Accounted API key. An Accounted://x") == "This is a Fortknox API key. An Accounted://x"
  assert [code for code, entry in REGISTRY.items() if re.search(r"\b[Aa]n Fortknox", entry.message_en + repr(entry.remediation))] == []
