"""Reads everything a kundförlust decision rests on, for one invoice (port of src/lib/customer-loss/state.ts): the invoice row, the
company's accounting method, the invoice's own posted voucher and its credit notes' vouchers, the earlier decisions, and the invoice's
latest collection case. The derivations are customer_loss_amounts'."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.invoices.collections_rows import Row, read_row, read_rows
from api.invoices.customer_loss_amounts import (
  booked_ore_on_ledger,
  is_receivable_account,
  live_confirmed,
  open_vat_by_account,
  reached_ledger_as_receivable,
  receivable_basis,
  reserve_outstanding,
)
from api.invoices.rounding import get_display_total
from api.money import round_ore


@dataclass(frozen=True, slots=True)
class CustomerLossState:
  invoice: Mapping[str, Any]
  accounting_method: str
  # The invoice's own voucher is posted and put the claim on 151x.
  booked: bool
  # The 151x account the invoice's voucher debited (1510 in practice).
  receivable_account: str
  # Output VAT per account still standing on the invoice.
  open_vat: Mapping[str, Decimal]
  # The receivable the invoice put on 151x, net of credit notes.
  basis: Decimal
  # The öresavrundning the invoice's own verifikat and its credit notes put on 3740, as a credit.
  ore_rounding: Decimal
  # The invoice's "Att betala" less its total (invoice_to_pay_rounding); None when a credit note changed what it asks for.
  to_pay_rounding: Decimal | None
  rows: Sequence[Mapping[str, Any]]
  reserve: Decimal
  confirmed: Mapping[str, Any] | None
  # {id, stage (provider-neutral), close_reason, is_open}
  latest_case: Mapping[str, Any] | None


_AMOUNTS = ("total", "paid_amount", "remaining_amount", "deduction_total")


async def load_customer_loss_state(session: AsyncSession, company_id: Any, invoice_id: Any) -> CustomerLossState | None:
  """None when the company has no such invoice (CUSTOMER_LOSS_INVOICE_NOT_FOUND)."""
  company, invoice_key = str(company_id), str(invoice_id)
  row = await read_row(
    session,
    """
    SELECT id, invoice_number, status, currency, total, paid_amount, remaining_amount, due_date, journal_entry_id, deduction_total,
           document_type, credited_invoice_id, ore_rounding
      FROM invoices WHERE company_id = CAST(:c AS uuid) AND id = CAST(:i AS uuid)
    """,
    c=company,
    i=invoice_key,
  )
  if row is None:
    return None
  invoice = {**{key: value for key, value in row.items() if key != "ore_rounding"}, **{key: round_ore(row[key] or 0) for key in _AMOUNTS}}
  settings = await read_row(session, "SELECT accounting_method, ore_rounding FROM company_settings WHERE company_id = CAST(:c AS uuid)", c=company) or {}
  own_lines = await _posted_lines(session, company, [row["journal_entry_id"]] if row["journal_entry_id"] else [])
  credit_note_lines = await _credit_note_lines(session, company, invoice_key)
  rows = await load_write_off_rows(session, company, invoice_key)
  booked = reached_ledger_as_receivable(own_lines)
  return CustomerLossState(
    invoice=invoice,
    accounting_method="cash" if settings.get("accounting_method") == "cash" else "accrual",
    booked=booked,
    receivable_account=next((x["account_number"] for x in own_lines if is_receivable_account(x["account_number"]) and (x["debit_amount"] or 0) > 0), "1510"),
    open_vat=open_vat_by_account(own_lines, credit_note_lines) if booked else {},
    basis=receivable_basis(own_lines, credit_note_lines) if booked else Decimal(0),
    ore_rounding=booked_ore_on_ledger(own_lines, credit_note_lines) if booked else Decimal(0),
    to_pay_rounding=invoice_to_pay_rounding(row, company_ore_rounding=settings.get("ore_rounding"), credited=bool(credit_note_lines)),
    rows=rows,
    reserve=reserve_outstanding(rows),
    confirmed=live_confirmed(rows),
    latest_case=await read_row(
      session,
      """
      SELECT id, stage, close_reason, is_open FROM collection_cases
       WHERE company_id = CAST(:c AS uuid) AND invoice_id = CAST(:i AS uuid) ORDER BY created_at DESC LIMIT 1
      """,
      c=company,
      i=invoice_key,
    ),
  )


def invoice_to_pay_rounding(invoice: Mapping[str, Any], *, company_ore_rounding: bool | None, credited: bool) -> Decimal | None:
  """The invoice's öresavrundning, "Att betala" less the total, as the PDF and the collection claim compute it (get_display_total: the
  invoice's own flag, else the company's, else on). None when a credit note's voucher stands against the invoice: what it asks for is
  then no longer its own total."""
  if credited:
    return None
  currency = invoice["currency"] if invoice["currency"] is not None else "SEK"
  company = {"ore_rounding": True if company_ore_rounding is None else company_ore_rounding}
  return get_display_total({"total": round_ore(invoice["total"] or 0), "currency": currency, "ore_rounding": invoice["ore_rounding"]}, company)[
    "rounding_delta"
  ]


async def _posted_lines(session: AsyncSession, company_id: str, entry_ids: Sequence[str]) -> list[Row]:
  """Lines of the given vouchers, only while they are posted (a stornoed voucher no longer counts)."""
  if not entry_ids:
    return []
  return await read_rows(
    session,
    """
    SELECT l.account_number, l.debit_amount, l.credit_amount
      FROM journal_entries e JOIN journal_entry_lines l ON l.journal_entry_id = e.id
     WHERE e.company_id = CAST(:c AS uuid) AND e.id = ANY(CAST(:ids AS uuid[])) AND e.status = 'posted'
     ORDER BY e.id, l.sort_order, l.id
    """,
    c=company_id,
    ids=list(entry_ids),
  )


async def _credit_note_lines(session: AsyncSession, company_id: str, invoice_id: str) -> list[Row]:
  notes = await read_rows(
    session,
    """
    SELECT journal_entry_id FROM invoices
     WHERE company_id = CAST(:c AS uuid) AND credited_invoice_id = CAST(:i AS uuid) AND status NOT IN ('draft', 'cancelled')
       AND journal_entry_id IS NOT NULL
    """,
    c=company_id,
    i=invoice_id,
  )
  return await _posted_lines(session, company_id, [note["journal_entry_id"] for note in notes])


async def load_write_off_rows(session: AsyncSession, company_id: Any, invoice_id: Any) -> list[Row]:
  """The invoice's decisions, oldest first; vat_by_rate as VatShares with Decimal amounts."""
  rows = await read_rows(
    session,
    """
    SELECT id, invoice_id, kind, entry_date, amount, net_amount, vat_amount, vat_by_rate, reserve_released, journal_entry_id,
           evidence_document_id, reason, case_id, reverses_id, decided_by, decided_at
      FROM invoice_write_offs WHERE company_id = CAST(:c AS uuid) AND invoice_id = CAST(:i AS uuid) ORDER BY decided_at
    """,
    c=str(company_id),
    i=str(invoice_id),
  )
  return [{**row, "vat_by_rate": [_share_of(share) for share in row["vat_by_rate"] or []]} for row in rows]


def _share_of(stored: Mapping[str, Any]) -> dict[str, Any]:
  return {**stored, "vat": Decimal(str(stored["vat"])), "base": Decimal(str(stored["base"]))}
