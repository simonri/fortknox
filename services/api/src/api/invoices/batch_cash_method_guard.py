"""src/lib/invoices/batch-cash-method-guard.ts (invoicing.api.03): the kontantmetoden guard for the samlingsbetalning
(the match_batch_allocate RPC).

The RPC settles every allocation as a pure clearing entry (customer invoices credited to 1510, supplier invoices
debited to 2440), which is correct only when the invoice already sits on the ledger. Under kontantmetoden nothing is
booked at issue, so a batch over such invoices would book the bank movement against an empty 1510/2440 and the sale or
purchase, with its moms, would never reach the ledger. The per-invoice paths book these through the generated cash
entries. Customer invoices in SEK paid in full are booked by the batch too (crm#1539): each one's part of the
samlingsverifikat is that same generated entry without its bank leg (plan_batch_cash_lines, the RPC's p_cash_lines). What
that entry cannot carry (supplier invoices, a mix with booked invoices, a foreign currency, an installment) still refuses
and routes to the per-invoice paths.

The invoice's own booking state decides, not only the company setting: an invoice booked at issue before a switch to
kontantmetoden still has a receivable/payable to clear, so the batch stays allowed for it.
"""

from collections.abc import Mapping, Sequence
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.read_in_slices import ID_READ_CHUNK
from api.bookkeeping.invoice_lines import build_invoice_cash_lines
from api.bookkeeping.rows import pg_row
from api.common.utils import chunk
from api.companies.accounting_method import SettingsRead, check_accounting_method
from api.companies.entity_type import resolve_company_entity_type
from api.currency.currency_utils import is_ledger_currency
from api.invoices.rows import select_one
from api.money import ORE_ROUNDING_SETTLEMENT_MAX, equal_ore, is_zero_ore, round_ore, to_double

BatchCashUnsupported = Literal["supplier_invoice", "mixed_with_booked", "foreign_currency", "partial_payment", "customer_share_mismatch"]

# A placeholder account for the bank leg the builder adds and this plan drops (the RPC books the real one on the row's
# settlement account). Not a BAS account, so it can never be mistaken for a revenue or moms line.
_BANK_LEG_MARKER = "BANK"


async def _rows(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  return [pg_row(r) for r in (await session.execute(text(sql), params)).mappings().all()]


def _unique(values: Sequence[Any]) -> list[str]:
  return list(dict.fromkeys(str(v) for v in values))


async def find_cash_method_unbooked_allocations(session: AsyncSession, company_id: Any, allocations: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
  """findCashMethodUnbookedAllocations: under kontantmetoden, the allocations whose invoice has no booking yet,
  {ok: True, unbooked: [{kind, id, invoice_number}]}; {ok: False, error} on a lookup failure so callers fail closed."""
  # Fail closed (accounted#58): a failed read or a missing row refuses the batch instead of reading as faktureringsmetoden.
  try:
    async with session.begin_nested():
      settings = await select_one(session, "SELECT accounting_method FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": str(company_id)})
    read = SettingsRead(settings)
  except DBAPIError as error:
    read = SettingsRead(None, error)
  method = check_accounting_method(read)
  if not method.ok:
    return {"ok": False, "error": method.error}
  if method.accounting_method != "cash":
    return {"ok": True, "unbooked": []}

  customer_ids = _unique([a["invoice_id"] for a in allocations if a.get("kind") == "customer_invoice" and a.get("invoice_id")])
  supplier_ids = _unique([a["supplier_invoice_id"] for a in allocations if a.get("kind") == "supplier_invoice" and a.get("supplier_invoice_id")])

  unbooked: list[dict[str, Any]] = []

  for part in chunk(customer_ids, ID_READ_CHUNK):
    try:
      async with session.begin_nested():
        rows = await _rows(
          session,
          "SELECT id, invoice_number, journal_entry_id FROM invoices WHERE id = ANY(CAST(:ids AS uuid[])) AND company_id = CAST(:c AS uuid)",
          {"ids": part, "c": str(company_id)},
        )
    except DBAPIError as error:
      return {"ok": False, "error": error}
    unbooked.extend({"kind": "customer_invoice", "id": row["id"], "invoice_number": row["invoice_number"]} for row in rows if not row["journal_entry_id"])

  for part in chunk(supplier_ids, ID_READ_CHUNK):
    try:
      async with session.begin_nested():
        rows = await _rows(
          session,
          "SELECT id, supplier_invoice_number, registration_journal_entry_id FROM supplier_invoices "
          + "WHERE id = ANY(CAST(:ids AS uuid[])) AND company_id = CAST(:c AS uuid)",
          {"ids": part, "c": str(company_id)},
        )
    except DBAPIError as error:
      return {"ok": False, "error": error}
    unbooked.extend(
      {"kind": "supplier_invoice", "id": row["id"], "invoice_number": row["supplier_invoice_number"]}
      for row in rows
      if not row["registration_journal_entry_id"]
    )

  return {"ok": True, "unbooked": unbooked}


def build_batch_cash_lines(
  allocations: Sequence[Mapping[str, Any]], invoices: Mapping[str, Mapping[str, Any]], transaction_currency: str | None, entity_type: str
) -> dict[str, Any]:
  """buildBatchCashLines: what match_batch_allocate books for each allocation (its p_cash_lines), from the invoice rows:
  {ok: True, cashLines: {invoice id: [{account_number, debit_amount, credit_amount, line_description?, dimensions?}]}} or
  {ok: False, unsupported, invoiceId?}.

  Under kontantmetoden the sale is booked at payment, so there is no 1510 to clear. Each invoice's part of the
  samlingsverifikat is exactly what the single-invoice cash match books (build_invoice_cash_lines): försäljning and
  utgående moms per rate, the customer's share only on a ROT/RUT invoice, and a sub-krona gap to what arrived on 3740,
  without its bank leg. What is left credits, net, the allocation's amount, which the RPC checks per invoice. Planned only
  for what that entry can carry: every allocation a customer invoice with no verifikat, SEK on a SEK row, nothing paid
  before and the allocation within a krona of what is owed. Anything else keeps the refusal, with the reason."""

  def refused(unsupported: BatchCashUnsupported, invoice_id: str | None = None) -> dict[str, Any]:
    return {"ok": False, "unsupported": unsupported, **({"invoiceId": invoice_id} if invoice_id else {})}

  cash_lines: dict[str, list[dict[str, Any]]] = {}
  for allocation in allocations:
    if allocation["kind"] != "customer_invoice" or not allocation.get("invoice_id"):
      return refused("supplier_invoice")
    invoice_id = str(allocation["invoice_id"])
    invoice = invoices.get(invoice_id)
    if invoice is None:
      return refused("mixed_with_booked", invoice_id)
    if not is_ledger_currency(invoice.get("currency")) or not is_ledger_currency(transaction_currency):
      return refused("foreign_currency", invoice_id)
    remaining = round_ore(invoice["remaining_amount"] if invoice.get("remaining_amount") is not None else invoice["total"])
    paid = invoice.get("paid_amount")
    gap = round_ore(to_double(remaining) - to_double(allocation["amount"]))
    if not is_zero_ore(paid if paid is not None else 0) or abs(gap) >= ORE_ROUNDING_SETTLEMENT_MAX:
      return refused("partial_payment", invoice_id)

    amount = round_ore(allocation["amount"])
    lines = build_invoice_cash_lines(invoice, entity_type, None, _BANK_LEG_MARKER, amount, None, {"deferDeductionShare": True})["lines"]
    bank_leg = [line for line in lines if line["account_number"] == _BANK_LEG_MARKER]
    # The builder takes what arrived on its bank leg when the customer share (from the items) is within a krona of it; when
    # the share it derives disagrees with the stored remaining_amount it books the share, and the invoice cannot settle on
    # this row.
    if len(bank_leg) != 1 or not equal_ore(bank_leg[0]["debit_amount"], amount) or bank_leg[0]["credit_amount"] != 0:
      return refused("customer_share_mismatch", invoice_id)
    cash_lines[invoice_id] = [
      {
        "account_number": line["account_number"],
        "debit_amount": round_ore(line["debit_amount"]),
        "credit_amount": round_ore(line["credit_amount"]),
        **({"line_description": line["line_description"]} if line.get("line_description") else {}),
        **({"dimensions": line["dimensions"]} if line.get("dimensions") else {}),
      }
      for line in lines
      if line["account_number"] != _BANK_LEG_MARKER
    ]
  return {"ok": True, "cashLines": cash_lines}


async def plan_batch_cash_lines(
  session: AsyncSession, company_id: Any, transaction_id: Any, allocations: Sequence[Mapping[str, Any]], unbooked: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
  """planBatchCashLines: the cash lines of a batch find_cash_method_unbooked_allocations flagged: reads the invoices with
  their items and the company's entity type, then build_batch_cash_lines. {ok: False, error} on a failed read."""
  if any(u["kind"] == "supplier_invoice" for u in unbooked):
    return {"ok": False, "unsupported": "supplier_invoice"}
  unbooked_ids = _unique([u["id"] for u in unbooked])
  for a in allocations:
    if a["kind"] != "customer_invoice":
      return {"ok": False, "unsupported": "supplier_invoice"}
    if not a.get("invoice_id") or str(a["invoice_id"]) not in unbooked_ids:
      return {"ok": False, "unsupported": "mixed_with_booked", **({"invoiceId": str(a["invoice_id"])} if a.get("invoice_id") else {})}

  company = str(company_id)
  try:
    async with session.begin_nested():
      transaction = await select_one(
        session,
        "SELECT currency FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
        {"id": str(transaction_id), "c": company},
      )
    # A missing row is the RPC's refusal (BATCH_TX_NOT_FOUND): plan nothing.
    if transaction is None:
      return {"ok": True, "cashLines": {}}

    invoices: dict[str, Any] = {}
    for part in chunk(unbooked_ids, ID_READ_CHUNK):
      async with session.begin_nested():
        rows = await _rows(
          session,
          "SELECT id, invoice_number, currency, exchange_rate, vat_treatment, delivery_country, subtotal, subtotal_sek, vat_amount, vat_amount_sek, "
          + "total, total_sek, default_dimensions, deduction_total, paid_amount, remaining_amount FROM invoices "
          + "WHERE id = ANY(CAST(:ids AS uuid[])) AND company_id = CAST(:c AS uuid)",
          {"ids": part, "c": company},
        )
        items = await _rows(
          session,
          "SELECT ii.* FROM invoice_items ii JOIN invoices i ON i.id = ii.invoice_id "
          + "WHERE i.id = ANY(CAST(:ids AS uuid[])) AND i.company_id = CAST(:c AS uuid) ORDER BY ii.sort_order, ii.id",
          {"ids": part, "c": company},
        )
      for row in rows:
        invoices[str(row["id"])] = {**row, "items": [item for item in items if item["invoice_id"] == row["id"]]}
    entity_type = await resolve_company_entity_type(session, company)
  except Exception as error:
    return {"ok": False, "error": error}
  return build_batch_cash_lines(allocations, invoices, transaction["currency"], entity_type)
