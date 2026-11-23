"""What a begäran's invoices actually carry on 1513, so a fully paid payout can clear the receivable to the öre (port
of src/lib/invoices/rot-rut-receivable.ts, ported early by invoicing.api.02).

The invoice debits 1513 with öre (the per-item deduction), the begäran asks Skatteverket for whole kronor
(BegartBelopp is truncated) and Skatteverket pays exactly that. Without the öre remainder the payout voucher leaves up
to 0,99 kr per invoice on 1513 forever.

The receivable per invoice is the net 1513 amount on that invoice's own live vouchers: the invoice voucher
(fakturametoden) and its payment vouchers (kontantmetoden debits 1513 at payment). A remainder is attributable only
when it is exactly what truncation leaves, 0 <= receivable - requested < 1 kr for every invoice; anything else is not
rounding, and the caller books the payout without it. The sums run on the TS's doubles.
"""

from collections.abc import Mapping
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.invoices.apply_invoice_payment import ROT_RUT_RECEIVABLE_ACCOUNT
from api.money import ORE_ROUNDING_SETTLEMENT_MAX, round_ore_double, to_double

_SETTLEMENT_MAX = to_double(ORE_ROUNDING_SETTLEMENT_MAX)
NO_ROUNDING: dict[str, Any] = {"rounding": 0.0, "invoiceCount": 0}


def _not_attributable(reason: str) -> dict[str, Any]:
  return {"attributable": False, "reason": reason}


async def _rows(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]] | None:
  """The rows of one read, or None when the database refused it (its own savepoint)."""
  try:
    async with session.begin_nested():
      return [dict(r) for r in (await session.execute(text(sql), params)).mappings().all()]
  except DBAPIError:
    return None


async def get_request_receivable(session: AsyncSession, company_id: Any, request_id: Any) -> dict[str, Any]:
  """{attributable: True, invoices: [{invoiceId, requested, receivable, rounding}], receivable, rounding} or
  {attributable: False, reason}."""
  items = await _rows(
    session,
    "SELECT invoice_id, requested_amount FROM rot_rut_payout_request_items WHERE request_id = CAST(:r AS uuid) ORDER BY created_at, id",
    {"r": str(request_id)},
  )
  if items is None:
    return _not_attributable("items query failed")
  if not items:
    return _not_attributable("no items")
  invoice_ids = [str(item["invoice_id"]) for item in items]

  invoices = await _rows(
    session,
    "SELECT id, journal_entry_id FROM invoices WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))",
    {"c": str(company_id), "ids": invoice_ids},
  )
  payments = await _rows(
    session,
    "SELECT invoice_id, journal_entry_id FROM invoice_payments WHERE invoice_id = ANY(CAST(:ids AS uuid[])) AND journal_entry_id IS NOT NULL",
    {"ids": invoice_ids},
  )
  if invoices is None or payments is None:
    return _not_attributable("invoice query failed")
  if len(invoices) != len(set(invoice_ids)):
    return _not_attributable("invoice not found")

  # Every voucher each invoice owns, deduplicated (a kontantmetod invoice can point at its own payment voucher).
  vouchers_by_invoice: dict[str, dict[str, None]] = {invoice_id: {} for invoice_id in invoice_ids}
  for invoice in invoices:
    if invoice["journal_entry_id"]:
      vouchers_by_invoice[str(invoice["id"])][str(invoice["journal_entry_id"])] = None
  for payment in payments:
    owned = vouchers_by_invoice.get(str(payment["invoice_id"]))
    if owned is not None:
      owned[str(payment["journal_entry_id"])] = None

  # A voucher shared by two invoices (a batch payment) carries 1513 lines that cannot be told apart per invoice.
  owner: dict[str, str] = {}
  for invoice_id, vouchers in vouchers_by_invoice.items():
    for voucher_id in vouchers:
      if voucher_id in owner and owner[voucher_id] != invoice_id:
        return _not_attributable("voucher shared between invoices")
      owner[voucher_id] = invoice_id
  if not owner:
    return _not_attributable("no vouchers")

  entries = await _rows(
    session,
    "SELECT id, status, reversed_by_id FROM journal_entries WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))",
    {"c": str(company_id), "ids": list(owner)},
  )
  if entries is None:
    return _not_attributable("voucher query failed")
  live = [str(e["id"]) for e in entries if e["status"] == "posted" and not e["reversed_by_id"]]

  receivable_by_invoice: dict[str, float] = dict.fromkeys(invoice_ids, 0.0)
  if live:
    lines = await _rows(
      session,
      """
        SELECT journal_entry_id, debit_amount, credit_amount FROM journal_entry_lines
         WHERE journal_entry_id = ANY(CAST(:ids AS uuid[])) AND account_number = :account
      """,
      {"ids": live, "account": ROT_RUT_RECEIVABLE_ACCOUNT},
    )
    if lines is None:
      return _not_attributable("line query failed")
    for line in lines:
      invoice_id = owner.get(str(line["journal_entry_id"]))
      if not invoice_id:
        continue
      debit = to_double(line["debit_amount"]) if line["debit_amount"] is not None else 0.0
      credit = to_double(line["credit_amount"]) if line["credit_amount"] is not None else 0.0
      receivable_by_invoice[invoice_id] = receivable_by_invoice[invoice_id] + debit - credit

  per_invoice: list[dict[str, Any]] = []
  for item in items:
    invoice_id = str(item["invoice_id"])
    requested = round_ore_double(to_double(item["requested_amount"]))
    receivable = round_ore_double(receivable_by_invoice.get(invoice_id, 0.0))
    rounding = round_ore_double(receivable - requested)
    # Exactly what truncating to whole kronor leaves, never more.
    if rounding < 0 or rounding >= _SETTLEMENT_MAX:
      return _not_attributable("remainder is not öre truncation")
    per_invoice.append({"invoiceId": invoice_id, "requested": requested, "receivable": receivable, "rounding": rounding})

  receivable_total = 0.0
  rounding_total = 0.0
  for inv in per_invoice:
    receivable_total += inv["receivable"]
  for inv in per_invoice:
    rounding_total += inv["rounding"]
  return {
    "attributable": True,
    "invoices": per_invoice,
    "receivable": round_ore_double(receivable_total),
    "rounding": round_ore_double(rounding_total),
  }


async def get_payout_ore_rounding(session: AsyncSession, company_id: Any, request: Mapping[str, Any], paid_amount: float) -> dict[str, Any]:
  """The öre rounding a fully paid leg books ({rounding, invoiceCount}): the request's total remainder when the payout
  equals the requested kronor and every invoice is attributable, else 0 (the voucher stays exactly as before)."""
  requested_total = round_ore_double(to_double(request["requested_total"]))
  if round_ore_double(to_double(paid_amount)) != requested_total:
    return dict(NO_ROUNDING)
  receivable = await get_request_receivable(session, company_id, request["id"])
  if not receivable["attributable"]:
    return dict(NO_ROUNDING)
  # The items must add up to the header, or the remainder belongs to nothing.
  items_total = 0.0
  for inv in receivable["invoices"]:
    items_total += inv["requested"]
  if round_ore_double(items_total) != requested_total:
    return dict(NO_ROUNDING)
  return {"rounding": receivable["rounding"], "invoiceCount": len(receivable["invoices"])}
