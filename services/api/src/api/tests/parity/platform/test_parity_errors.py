"""The lib/errors port against Node (fixtures from docs/port/tools/parity/record_platform_errors.py): the Swedish-text
heuristics over every registry message and generated text, getErrorMessage and getStructuredError over every
registered code in each envelope shape plus database errors, route bodies and thrown errors, foreignKeyRefusal, and
the bank-connection callback messages.

A recorded `{"$error": message, ...props}` is a thrown Error with own props; here it is an exception with those
attributes. The recording carries Accounted's branding: expected strings are rebranded as error_registry.py was.

The recording is at the f55bc8614 pin (platform.delta.05), registry included. The registry itself reaches the pin with
platform.delta.06, so the two mappers' cases are behind_pin on structured-errors.ts until then. Two subjects of other
open work are left out while they are: the bank-sync hold sentences (banking's syncHoldMessage, a non-throwing stub
in api.transactions.sync_hold_message) and a fractional öre amount in formatCurrency (lib/utils.ts, platform.delta.07).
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
from api.tests.port_manifest import behind_pin, pending_repin
from api.transactions.sync_hold_message import sync_hold_message


def _rebrand(value: Any) -> Any:
  if isinstance(value, str):
    return re.sub(r"Accounted(?!://)", "Fortknox", re.sub(r"\b([Aa])n Accounted(?!://)", r"\1 Fortknox", value))
  if isinstance(value, dict):
    return {k: _rebrand(v) for k, v in value.items()}
  if isinstance(value, list):
    return [_rebrand(v) for v in value]
  return value


REGISTRY_AT_PIN = behind_pin("files", "src/lib/errors/structured-errors.ts", "the recording's registry sentences arrive with error_registry.py at the pin")

UTILS_AT_PIN = "src/lib/utils.ts" not in pending_repin("files")

# banking's syncHoldMessage words these codes itself; its stub answers None, so the registry's line stands meanwhile.
SYNC_HOLD_CODES = ("BANK_SYNC_COOLDOWN", "BANK_RATE_LIMITED", "BANK_THROTTLED")


def _code_of(value: Any) -> Any:
  if isinstance(value, dict):
    inner = value.get("error")
    return inner.get("code") if isinstance(inner, dict) else value.get("code")
  return None


def _waits_on_other_work(value: Any) -> bool:
  """A case whose answer comes from code another open chunk or module brings to the pin (module docstring)."""
  if _code_of(value) in SYNC_HOLD_CODES and sync_hold_message(_code_of(value), None, "sv") is None:
    return True
  if not UTILS_AT_PIN and _code_of(value) == "JOURNAL_ENTRY_NOT_BALANCED":
    details = value["error"].get("details") if isinstance(value.get("error"), dict) else None
    return isinstance(details, dict) and any(isinstance(v, Decimal) and v != int(v) for v in details.values())
  return False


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
  fixture.cases[:] = [type(c)(args=c.args, result=_rebrand(c.result)) for c in fixture.cases if not _waits_on_other_work(c.args[0])]
  assert_parity(fn, fixture)


def test_swedish_heuristics_match_ts(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("platform/errors_swedish.expected.json.gz")
  assert len(fixture.cases) == 7060
  assert_parity(lambda text: {"user": is_swedish_user_message(text), "looks": looks_like_user_facing_swedish(text)}, fixture)


@REGISTRY_AT_PIN
def test_get_error_message_matches_ts(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("platform/errors_message.expected.json.gz")
  assert len(fixture.cases) == 15821

  def call(value: Any, options: dict[str, Any]) -> str:
    if isinstance(value, Decimal):
      value = int(value)
    return get_error_message(_revive(value), **_options(options))

  _check(fixture, call, assert_parity)


@REGISTRY_AT_PIN
def test_get_structured_error_matches_ts(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("platform/errors_structured.expected.json.gz")
  assert len(fixture.cases) == 10569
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
