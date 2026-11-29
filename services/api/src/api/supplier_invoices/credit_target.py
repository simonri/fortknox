"""Which registered supplier invoice a supplier's credit note credits (issue #2980): the rest of
src/lib/supplier-invoices/credit-target.ts, ported early by purchasing.api.02 for GET
/extensions/ext/invoice-inbox/items/{id}/credit-target (credit_amount, compare_credit_to_invoice and
credit_note_from_reading came with purchasing.api.01, in api.supplier_invoices.credit).

A kreditfaktura must reference the invoice it changes (ML 17 kap 22 §), so the referenced invoice number is the strong
key. Without one, the same supplier and the same amount is the fallback. A single fit is a proposal the person confirms,
several fits are handed back as candidates, and a credit note that covers only part of the invoice is never routed to
the full credit. `pick_credit_target` is pure; the loaders around it read the pool and the credit note's reading.
"""

import re
from collections.abc import Mapping
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_value
from api.money import round_ore, to_double
from api.supplier_invoices.credit import compare_credit_to_invoice, credit_amount, credit_note_from_reading
from api.suppliers.match import match_supplier_by_identity, supplier_identity_from

type CreditTargetStatus = Literal["matched", "partial", "amount_differs", "already_credited", "ambiguous", "none"]


class CreditTargetCandidate(TypedDict):
  supplier_invoice_id: str
  supplier_invoice_number: str | None
  arrival_number: int | None
  supplier_id: str
  supplier_name: str | None
  invoice_date: str
  status: str
  currency: str
  total: float


class CreditTargetResolution(TypedDict):
  status: CreditTargetStatus
  matched_on: Literal["invoice_number", "supplier_amount"] | None
  invoice: CreditTargetCandidate | None
  candidates: list[CreditTargetCandidate]
  credit_total: float | None


CREDIT_TARGET_PICK_LIMIT = 10
"""How many of a supplier's invoices a 'none' answer offers to pick from."""

# Bound on the supplier pool: the newest invoices, where an unhandled credit note's original sits.
_POOL_LIMIT = 500
_SPACES = re.compile(r"\s+")
_DIGITS = re.compile(r"^\d+\Z")
_LEADING_ZEROS = re.compile(r"^0+(?=\d)")
_LIKE_META = re.compile(r"[\\%_]")


def normalize_invoice_number(value: str | None) -> str:
  """Invoice numbers as people and OCR write them: case, spaces and a leading '#' or leading zeros do not make a
  different invoice."""
  compact = _SPACES.sub("", (value or "").upper()).removeprefix("#")
  return _LEADING_ZEROS.sub("", compact, count=1) if _DIGITS.match(compact) else compact


def _creditable(candidate: CreditTargetCandidate) -> bool:
  return candidate["status"] not in ("credited", "reversed")


def _same_currency(candidate: CreditTargetCandidate, currency: str | None) -> bool:
  return not currency or candidate["currency"].upper() == currency.upper()


def pick_credit_target(pool: list[CreditTargetCandidate], reading: Mapping[str, Any]) -> CreditTargetResolution:
  """`reading` is a CreditNoteReading: {supplierId, referencedNumber, total, currency}."""
  credit_total = credit_amount(reading.get("total"))
  supplier_id = reading.get("supplierId")

  reference = normalize_invoice_number(reading.get("referencedNumber"))
  if reference:
    by_number = [
      c for c in pool if normalize_invoice_number(c["supplier_invoice_number"]) == reference and (not supplier_id or c["supplier_id"] == supplier_id)
    ]
    open_ = [c for c in by_number if _creditable(c)]
    if len(open_) == 1:
      invoice = open_[0]
      verdict = compare_credit_to_invoice(reading, invoice)
      status: CreditTargetStatus = "matched" if verdict == "full" else "partial" if verdict == "partial" else "amount_differs"
      return {"credit_total": credit_total, "status": status, "matched_on": "invoice_number", "invoice": invoice, "candidates": [invoice]}
    if len(open_) > 1:
      return {"credit_total": credit_total, "status": "ambiguous", "matched_on": None, "invoice": None, "candidates": open_}
    if by_number:
      return {"credit_total": credit_total, "status": "already_credited", "matched_on": "invoice_number", "invoice": by_number[0], "candidates": []}

  supplier_open = [c for c in pool if c["supplier_id"] == supplier_id and _creditable(c)] if supplier_id else []
  if credit_total is not None and supplier_open:
    same_amount = [c for c in supplier_open if _same_currency(c, reading.get("currency")) and to_double(round_ore(c["total"])) == credit_total]
    if len(same_amount) == 1:
      return {"credit_total": credit_total, "status": "matched", "matched_on": "supplier_amount", "invoice": same_amount[0], "candidates": same_amount}
    if len(same_amount) > 1:
      return {"credit_total": credit_total, "status": "ambiguous", "matched_on": None, "invoice": None, "candidates": same_amount}

  return {"credit_total": credit_total, "status": "none", "matched_on": None, "invoice": None, "candidates": supplier_open[:CREDIT_TARGET_PICK_LIMIT]}


_POOL = """
  SELECT si.id, si.supplier_id, si.supplier_invoice_number, si.arrival_number, si.invoice_date, si.status, si.currency, si.total,
         (SELECT s.name FROM suppliers s WHERE s.id = si.supplier_id) AS supplier_name
    FROM supplier_invoices si
   WHERE si.company_id = CAST(:c AS uuid) AND si.is_credit_note = false AND si.total > 0
"""


def _candidate(row: Mapping[str, Any]) -> CreditTargetCandidate:
  return {
    "supplier_invoice_id": str(row["id"]),
    "supplier_invoice_number": row["supplier_invoice_number"],
    "arrival_number": row["arrival_number"],
    "supplier_id": str(row["supplier_id"]),
    "supplier_name": row["supplier_name"],
    "invoice_date": pg_value(row["invoice_date"]),
    "status": row["status"],
    "currency": row["currency"],
    "total": to_double(row["total"]),
  }


async def _load_credit_target_pool(session: AsyncSession, company_id: UUID | str, reading: Mapping[str, Any]) -> list[CreditTargetCandidate]:
  """The supplier's invoices (newest first) when the supplier is known, else the company's invoices carrying the
  referenced number. Credit notes and non-positive rows are never targets. A failed read raises."""
  params: dict[str, Any] = {"c": str(company_id)}
  supplier_id = reading.get("supplierId")
  referenced = reading.get("referencedNumber")
  if supplier_id:
    sql = _POOL + " AND si.supplier_id = CAST(:s AS uuid) ORDER BY si.invoice_date DESC LIMIT :n"
    params |= {"s": str(supplier_id), "n": _POOL_LIMIT}
  elif isinstance(referenced, str) and referenced.strip():
    # .ilike(): PostgREST turned each `*` into `%`.
    pattern = _LIKE_META.sub(lambda m: "\\" + m.group(0), referenced.strip()).replace("*", "%")
    sql = _POOL + " AND si.supplier_invoice_number ILIKE :p LIMIT 50"
    params["p"] = pattern
  else:
    return []
  async with session.begin_nested():
    rows = (await session.execute(text(sql), params)).mappings().all()
  return [_candidate(r) for r in rows]


async def resolve_credit_target(session: AsyncSession, company_id: UUID | str, reading: Mapping[str, Any]) -> CreditTargetResolution:
  pool = await _load_credit_target_pool(session, company_id, reading)
  return pick_credit_target(pool, reading)


async def resolve_inbox_credit_target(
  session: AsyncSession, company_id: UUID | str, item: Mapping[str, Any], *, supplier_id: str | None = None
) -> CreditTargetResolution:
  """resolveInboxCreditTarget: the supplier is the one picked on the item, else the one the reading identifies;
  `supplier_id` overrides both."""
  extracted = item.get("extracted_data")
  reading = credit_note_from_reading(extracted if isinstance(extracted, Mapping) else None)
  resolved = supplier_id if supplier_id is not None else item.get("matched_supplier_id")
  if not resolved:
    supplier = extracted.get("supplier") if isinstance(extracted, Mapping) else None
    match = await match_supplier_by_identity(session, company_id, supplier_identity_from(supplier))
    resolved = match.supplier_id if match is not None else None
  return await resolve_credit_target(
    session,
    company_id,
    {
      "supplierId": str(resolved) if resolved else None,
      "referencedNumber": reading["referencedNumber"],
      "total": reading["total"],
      "currency": reading["currency"],
    },
  )
