"""VAT number validation against the EU VIES REST API (src/lib/vat/vies-client.ts)."""

import asyncio
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, TypedDict

from api.common import fetch as fetch_module
from api.common.abort import AbortController
from api.common.js_regex import js_re
from api.common.logger import create_logger
from api.common.observability.redact import iso_string
from api.vat.eu_countries import EU_COUNTRIES

log = create_logger("vies-client")

VIES_TIMEOUT_MS = 10_000

_VALID_VIES_PREFIXES = frozenset(c["vatPrefix"] for c in EU_COUNTRIES)
_WHITESPACE = js_re(r"\s")

# VIES `userError` values that carry a definitive verdict. VALID and INVALID mirror `isValid`; INVALID_INPUT means the number
# itself is malformed for that member state. Every other code (MS_UNAVAILABLE, MS_MAX_CONCURRENT_REQ, TIMEOUT,
# SERVICE_UNAVAILABLE, ...) means the member state could not be asked, and VIES still answers HTTP 200 with `isValid: false`.
# Reading that as "invalid" told users that correct numbers were wrong, so anything outside this set is "unavailable".
_DEFINITIVE_USER_ERRORS = frozenset({"VALID", "INVALID", "INVALID_INPUT"})

# Concurrency throttles clear quickly: worth exactly one retry.
_RETRYABLE_USER_ERRORS = frozenset({"MS_MAX_CONCURRENT_REQ", "MS_MAX_CONCURRENT_REQ_TIME", "GLOBAL_MAX_CONCURRENT_REQ", "GLOBAL_MAX_CONCURRENT_REQ_TIME"})

VIES_RETRY_DELAY_MS = 1_500

_UNAVAILABLE_MESSAGE = "VAT validation service unavailable. Please try again later."


class ParsedVatNumber(TypedDict):
  vies_prefix: str
  vat_number: str


def parse_vat_number(raw: str) -> ParsedVatNumber | None:
  """parseVatNumber: a raw VAT number's VIES prefix and national part (VIES uses EL for Greece, not GR), or None when the
  prefix is not a valid EU country."""
  cleaned = _WHITESPACE.sub("", raw).upper()
  if len(cleaned) < 3:
    return None
  prefix = "EL" if cleaned[:2] == "GR" else cleaned[:2]
  return {"vies_prefix": prefix, "vat_number": cleaned[2:]} if prefix in _VALID_VIES_PREFIXES else None


def validate_vat_format(vies_prefix: str, vat_number: str) -> bool:
  """validateVatFormat: the format of a VAT number against the country's pattern."""
  # Imported on call: the invariants package reads the companies, which reach back into this one.
  from api.common.invariants.vat_number import VAT_FORMAT_PATTERNS

  pattern = VAT_FORMAT_PATTERNS.get(vies_prefix)
  return pattern is not None and pattern.search(vat_number) is not None


async def _fetch_vies(vies_prefix: str, vat_number: str) -> dict[str, Any] | None:
  controller = AbortController()
  timeout = asyncio.get_running_loop().call_later(VIES_TIMEOUT_MS / 1000, controller.abort)
  try:
    response = await fetch_module.fetch(
      f"https://ec.europa.eu/taxation_customs/vies/rest-api/ms/{vies_prefix}/vat/{vat_number}",
      {"method": "GET", "headers": {"Accept": "application/json"}, "signal": controller.signal},
    )
    if not response.is_success:
      await response.aclose()
      return None
    await response.aread()
    data = response.json()
    if isinstance(data, dict):
      return data
    # A JSON value that is no object has none of the fields, which reads as "not valid"; a falsy one as no answer.
    return {} if data or data == [] else None
  finally:
    timeout.cancel()


def _is_definitive(data: Mapping[str, Any]) -> bool:
  if data.get("isValid") is True:
    return True
  return "userError" not in data or data["userError"] in _DEFINITIVE_USER_ERRORS


async def validate_vat_number(raw_vat_number: str, *, retry_delay_ms: int = VIES_RETRY_DELAY_MS) -> dict[str, Any]:
  """validateVatNumber: the prefix and format are checked locally, then the VIES REST API is asked with a 10 s timeout,
  retrying once after a short delay when VIES reports a concurrency throttle.

  Answers the VatValidationResult dict: `valid`, and `unavailable`, `name`, `address`, `country_code`, `vat_number` and
  `error` where they apply. `unavailable: True` means VIES gave no verdict (member state down, throttled, timeout, network):
  `valid` is then False but must not be read or stored as "invalid". Never raises."""
  parsed = parse_vat_number(raw_vat_number)
  if parsed is None:
    return {"valid": False, "error": "Invalid or non-EU country prefix"}

  prefix, number = parsed["vies_prefix"], parsed["vat_number"]
  identity = {"country_code": prefix, "vat_number": f"{prefix}{number}"}
  if not validate_vat_format(prefix, number):
    return {"valid": False, **identity, "error": "Invalid VAT number format"}

  unavailable = {"valid": False, "unavailable": True, **identity, "error": _UNAVAILABLE_MESSAGE}
  try:
    data = await _fetch_vies(prefix, number)
    if data is not None and not _is_definitive(data) and data.get("userError") in _RETRYABLE_USER_ERRORS:
      await asyncio.sleep(retry_delay_ms / 1000)
      data = await _fetch_vies(prefix, number)

    if data is None:
      return unavailable
    if not _is_definitive(data):
      log.warn("VIES gave no verdict", {"country": prefix, "userError": data.get("userError")})
      return unavailable

    result: dict[str, Any] = {"valid": data.get("isValid") is True}
    for field in ("name", "address"):
      if data.get(field):
        result[field] = data[field]
    result |= identity
    if data.get("userError") == "INVALID_INPUT":
      result["error"] = "Invalid VAT number format"
    return result
  except Exception as error:
    log.error("VIES API error:", error)  # noqa: TRY400 (the TS log call, the error serialized by the logger)
    return {**unavailable, "error": "Could not verify VAT number. Service temporarily unavailable."}


def vat_validation_columns(result: Mapping[str, Any], previous_vat_number: str | None, next_vat_number: str) -> dict[str, Any] | None:
  """vatValidationColumns: the {vat_number_validated, vat_number_validated_at} columns to write after re-validating a
  customer's VAT number on update, or None to leave them untouched. A VIES outage must not wipe an earlier successful check
  of the same number; a changed number is unverified until VIES answers."""
  if result.get("unavailable"):

    def normalize(value: str) -> str:
      return _WHITESPACE.sub("", value).upper()

    if previous_vat_number and normalize(previous_vat_number) == normalize(next_vat_number):
      return None
    return {"vat_number_validated": False, "vat_number_validated_at": None}
  return {"vat_number_validated": result["valid"], "vat_number_validated_at": iso_string(datetime.now(UTC)) if result["valid"] else None}
