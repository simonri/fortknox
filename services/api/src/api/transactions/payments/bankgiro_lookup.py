"""Bankgiro Lookup: fraud and typo protection around bankgiro and plusgiro payments, through Accounted Connect's payments family
(port of src/lib/payments/bankgiro-lookup.ts), served by the provider's premium Bankgiro Lookup product.

  lookup_creditor_name          the name Bankgirot has registered for a giro number and, with an OCR, whether the creditor accepts
                                it: shown before a person signs a payment to a new or changed account, and when a supplier card is
                                saved.
  lookup_company_giro_numbers   the giro numbers registered to the company's own organisationsnummer: offered when the invoice
                                payee is set up.

Every provider call may cost the premium fee, so the whole feature sits behind FORTKNOX_OPENPAYMENTS_BANKGIRO_LOOKUP=true: with the
flag off, or without a connector key, every answer is `{enabled: False}` and Connect is never called. Answers are cached in the
process for ten minutes per company and question (a dialog re-render never pays twice); a provider refusal is not cached, so a
later attempt may still succeed.

A lookup is advice, never a gate: nothing here raises for a provider failure. The answer says `available: False` with a reason
and the caller shows nothing or a quiet note; the person may still proceed.
"""

import re
import time
from collections.abc import Callable, Mapping
from typing import Any, Literal

from api.auth.bankid_signer import signer_personal_number_on_file
from api.common.zod import js_trim
from api.companies.org_number import company_org_number
from api.mcp import service as connector
from api.onboarding import service as onboarding_service
from api.payment_files.luhn import validate_bankgiro_number, validate_plusgiro_number
from api.settings import settings
from api.transactions.operation_context import OperationContext
from api.transactions.payments.supplier_payee import giro_message

BANKGIRO_LOOKUP_CACHE_TTL_MS = 10 * 60 * 1000
"""Ten minutes: long enough for a dialog's re-renders and a second look, short enough that a corrected registration shows the same
day."""

_LOOKUP_TIMEOUT_MS = 30_000
"""Connect's own client timeout is 20 s; wait long enough to hear its answer."""

type LookupUnavailableReason = Literal["premium_not_enabled", "provider_refused", "not_found", "invalid_number", "org_number_missing"]
"""Why a switched-on lookup has no answer: the contract's reasons, plus two decided here before any call: `invalid_number` (the giro
fails its check digit, so Bankgirot cannot know it) and `org_number_missing` (the company has no organisationsnummer to ask as)."""

LOOKUP_UNAVAILABLE_REASONS: tuple[LookupUnavailableReason, ...] = (
  "premium_not_enabled",
  "provider_refused",
  "not_found",
  "invalid_number",
  "org_number_missing",
)

_NON_DIGITS = re.compile(r"[^0-9]")
_OCR_SEPARATORS = re.compile(r"[\s-]")
_OCR = re.compile(r"[0-9]{2,25}")

type _Cache = dict[tuple[str, ...], tuple[float, dict[str, Any]]]
_creditor_cache: _Cache = {}
_giro_numbers_cache: _Cache = {}


def _now_ms() -> float:
  return time.time() * 1000


def bankgiro_lookup_enabled() -> bool:
  """bankgiroLookupEnabled: whether the premium lookups are switched on for this installation; read on every call."""
  return js_trim(settings.OPENPAYMENTS_BANKGIRO_LOOKUP) == "true"


def reset_bankgiro_lookup_cache() -> None:
  """Tests only."""
  _creditor_cache.clear()
  _giro_numbers_cache.clear()


def _read_cache(cache: _Cache, key: tuple[str, ...], now: float) -> dict[str, Any] | None:
  hit = cache.get(key)
  if hit is None:
    return None
  if hit[0] <= now:
    del cache[key]
    return None
  return hit[1]


def _unavailable(reason: LookupUnavailableReason) -> dict[str, Any]:
  return {"enabled": True, "available": False, "reason": reason}


def _cacheable(answer: Mapping[str, Any]) -> bool:
  """Only answers worth repeating are kept: a provider failure is asked again next time."""
  return answer["available"] or answer["reason"] in ("not_found", "premium_not_enabled")


def _digits(value: str) -> str:
  return _NON_DIGITS.sub("", value)


def _ocr_for_wire(ocr: str | None) -> str | None:
  """The OCR as the contract takes it (2 to 25 digits), or None when the value is no OCR at all."""
  cleaned = _OCR_SEPARATORS.sub("", ocr or "")
  return cleaned if _OCR.fullmatch(cleaned) else None


async def _lookup_party(ctx: OperationContext) -> dict[str, str | None] | None:
  org_number = await company_org_number(ctx.session, ctx.company_id)
  if not org_number:
    return None
  # Never raises: a person with no BankID login still gets the lookup.
  signer = await signer_personal_number_on_file(ctx.session, ctx.user_id)
  return {"orgNumber": org_number, "signerPersonalNumber": _digits(signer) if signer else None}


async def bankgiro_lookup_open(ctx: OperationContext) -> bool:
  """bankgiroLookupOpen: whether anything may be asked for this company: the flag, a connector key, and not a sandbox company (a
  demo must never cost a premium fee or reach a real registry). Asks nothing of the provider: the forms' probe."""
  if not bankgiro_lookup_enabled():
    return False
  if not connector.payments_connector_mode():
    return False
  return not await onboarding_service.is_sandbox_company(ctx.session, ctx.company_id)


async def _ask(ctx: OperationContext, operation: connector.PaymentsOperation, upstream: dict[str, str], body: Mapping[str, Any], fetch: Any) -> Any:
  return await connector.call_connector_operation(
    upstream=upstream,
    operation=f"payments.{operation}",
    definition=connector.PAYMENTS_OPERATIONS[operation],
    body=body,
    company_id=str(ctx.company_id),
    timeout_ms=_LOOKUP_TIMEOUT_MS,
    fetch=fetch,
  )


async def lookup_creditor_name(ctx: OperationContext, input_: Mapping[str, Any], *, now: Callable[[], float] = _now_ms, fetch: Any = None) -> dict[str, Any]:
  """lookupCreditorName over `{giro, type, ocr, invoiceRef}`: the name Bankgirot has registered for a bankgiro or plusgiro number
  and, when the payment carries an OCR, whether the creditor accepts it. `{enabled: False}`, `{enabled, available: False, reason}`
  or `{enabled, available: True, creditorName, ocrValid, warnings}`. `now` is the cache's clock (epoch ms)."""
  if not await bankgiro_lookup_open(ctx):
    return {"enabled": False}

  bankgiro = input_["type"] == "bankgiro"
  giro = _digits(input_["giro"])
  if not (validate_bankgiro_number(giro) if bankgiro else validate_plusgiro_number(giro)):
    return _unavailable("invalid_number")
  # A valid plusgiro may be as short as two digits, but the provider takes five at least: nothing to ask, and nothing to pay for.
  if len(giro) < 5:
    return _unavailable("provider_refused")
  ocr_ref = _ocr_for_wire(input_.get("ocr"))
  invoice_ref = None if ocr_ref else giro_message(input_.get("invoiceRef") or "") or None

  key = (str(ctx.company_id), input_["type"], giro, ocr_ref or "", invoice_ref or "")
  cached = _read_cache(_creditor_cache, key, now())
  if cached is not None:
    return cached

  party = await _lookup_party(ctx)
  if party is None:
    return _unavailable("org_number_missing")
  upstream = connector.payments_connector_mode()
  if not upstream:
    return {"enabled": False}

  body: dict[str, Any] = {"party": party, "giroNumber": giro, "giroType": "BANKGIRO" if bankgiro else "PLUSGIRO"}
  if ocr_ref:
    body["ocrRef"] = ocr_ref
  if invoice_ref:
    body["invoiceRef"] = invoice_ref
  try:
    result = await _ask(ctx, "lookupCreditor", upstream, body, fetch)
    answer = (
      {
        "enabled": True,
        "available": True,
        "creditorName": result["creditorName"],
        "ocrValid": result["ocrValid"],
        "warnings": result["warnings"],
      }
      if result["available"]
      else _unavailable(result["reason"])
    )
  except Exception as error:
    # Advice, never a gate: the person pays without the name rather than not at all.
    ctx.log.warning("bankgiro lookup: Connect did not answer", type=input_["type"], err=str(error))
    answer = _unavailable("provider_refused")
  if _cacheable(answer):
    _creditor_cache[key] = (now() + BANKGIRO_LOOKUP_CACHE_TTL_MS, answer)
  return answer


async def lookup_company_giro_numbers(ctx: OperationContext, *, now: Callable[[], float] = _now_ms, fetch: Any = None) -> dict[str, Any]:
  """lookupCompanyGiroNumbers: the giro numbers registered to the company's own organisationsnummer. As lookup_creditor_name, with
  `giroNumbers` ({number, type, name}) when available."""
  if not await bankgiro_lookup_open(ctx):
    return {"enabled": False}

  key = (str(ctx.company_id),)
  cached = _read_cache(_giro_numbers_cache, key, now())
  if cached is not None:
    return cached

  party = await _lookup_party(ctx)
  if party is None:
    return _unavailable("org_number_missing")
  upstream = connector.payments_connector_mode()
  if not upstream:
    return {"enabled": False}

  try:
    result = await _ask(ctx, "lookupGiroNumbers", upstream, {"party": party}, fetch)
    answer = (
      {
        "enabled": True,
        "available": True,
        "giroNumbers": [{"number": giro["number"], "type": giro["type"], "name": giro["name"]} for giro in result["giroNumbers"]],
      }
      if result["available"]
      else _unavailable(result["reason"])
    )
  except Exception as error:
    ctx.log.warning("bankgiro lookup: Connect did not answer the giro numbers", err=str(error))
    answer = _unavailable("provider_refused")
  if _cacheable(answer):
    _giro_numbers_cache[key] = (now() + BANKGIRO_LOOKUP_CACHE_TTL_MS, answer)
  return answer
