"""Give a supplier the payment details its scanned or Peppol-delivered invoice carries: port of
src/lib/supplier-invoices/payment-details-backfill.ts (purchasing.api.06).

The extraction reads the supplier's bankgiro, plusgiro, IBAN and BIC with everything else on the invoice. A supplier
that lacks one takes it from the invoice, so its invoices can go into a betalfil. Each detail is validated on its own,
nothing invalid is stored, and a value already on the supplier is never overwritten.
"""

from collections.abc import Mapping
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt
from api.cash_accounts.service import normalize_iban
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.payment_files.luhn import format_bankgiro_number, format_plusgiro_number, validate_bankgiro_number, validate_plusgiro_number

type PaymentColumn = Literal["bankgiro", "plusgiro", "iban", "bic"]

_COLUMNS: tuple[PaymentColumn, ...] = ("bankgiro", "plusgiro", "iban", "bic")


class SupplierPaymentColumns(TypedDict, total=False):
  bankgiro: str | None
  plusgiro: str | None
  iban: str | None
  bic: str | None


def is_valid_iban(raw: str | None) -> bool:
  """ISO 7064 mod 97-10 over the rearranged IBAN; the cheap check that rejects a misread digit."""
  iban = normalize_iban(raw)
  if not iban or not js_re(r"^[A-Z]{2}\d{2}[A-Z0-9]{11,30}$").search(iban):
    return False
  rearranged = iban[4:] + iban[:4]
  remainder = 0
  for ch in rearranged:
    value = str(ord(ch) - 55) if ch >= "A" else ch
    for digit in value:
      remainder = (remainder * 10 + int(digit)) % 97
  return remainder == 1


def _compact_upper(raw: str | None) -> str:
  return js_re(r"\s+", "g").sub("", raw or "").upper()


def is_valid_bic(raw: str | None) -> bool:
  return js_re(r"^[A-Z]{6}[A-Z0-9]{2}([A-Z0-9]{3})?$").search(_compact_upper(raw)) is not None


def clean_supplier_payment_details(details: Mapping[str, Any] | None) -> SupplierPaymentColumns:
  """The details worth writing: each one validated on its own, so a misread bankgiro never blocks a correct IBAN."""
  details = details or {}
  out: SupplierPaymentColumns = {}
  bg = js_trim(details.get("bankgiro") or "")
  if bg and validate_bankgiro_number(bg):
    out["bankgiro"] = format_bankgiro_number(bg)
  pg = js_trim(details.get("plusgiro") or "")
  if pg and validate_plusgiro_number(pg):
    out["plusgiro"] = format_plusgiro_number(pg)
  if is_valid_iban(details.get("iban")):
    out["iban"] = normalize_iban(details.get("iban"))
  if is_valid_bic(details.get("bic")):
    out["bic"] = _compact_upper(details.get("bic"))
  return out


def plan_supplier_payment_backfill(existing: Mapping[str, Any], details: Mapping[str, Any] | None) -> SupplierPaymentColumns:
  """Which of the cleaned details the supplier row still lacks. Existing values are never overwritten: a person who
  typed a bankgiro by hand is right over a scan, and a supplier that changed giro is told through the supplier card."""
  clean = clean_supplier_payment_details(details)
  plan: SupplierPaymentColumns = {}
  for key in _COLUMNS:
    if clean.get(key) and not js_trim(existing.get(key) or ""):
      plan[key] = clean[key]
  return plan


async def backfill_supplier_payment_details(
  session: AsyncSession, company_id: UUID | str, supplier_id: str, details: Mapping[str, Any] | None
) -> SupplierPaymentColumns:
  """Write the details the supplier lacks. Returns the columns written, empty when there was nothing to add. Never
  raises a database error: a failed backfill must not stop the invoice that carried it."""
  clean = clean_supplier_payment_details(details)
  if not clean:
    return {}
  params = {"id": str(supplier_id), "c": str(company_id)}
  found = await attempt(
    session,
    "SELECT bankgiro, plusgiro, iban, bic FROM suppliers WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
    params,
  )
  if found.error is not None or found.first is None:
    return {}
  current = found.first
  plan = plan_supplier_payment_backfill(current, clean)
  if not plan:
    return {}
  # Every column is written, the untouched ones with the value they already hold.
  values = {key: plan[key] if key in plan else current.get(key) for key in _COLUMNS}
  updated = await attempt(
    session,
    """UPDATE suppliers SET bankgiro = :bankgiro, plusgiro = :plusgiro, iban = :iban, bic = :bic
        WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)""",
    {**params, **values},
  )
  return {} if updated.error is not None else plan
