"""Before a supplier invoice is registered: is its number, or its payment reference, already on a live invoice of the same
supplier? Port of src/lib/supplier-invoices/duplicate-lookup.ts.

The number is unique per supplier among live invoices (idx_supplier_invoices_company_supplier_number), so a hit there is
the invoice the create route will refuse. A payment reference has no such rule, and must not get one: a supplier that
invoices through a fakturaservice prints the same OCR on every invoice. So the reference only warns:

  - on ONE other live invoice it may be the same invoice registered under another number: a person acknowledges it;
  - on two or more it is how this supplier invoices: nothing is asked, unless one of them is the same document again (the
    same invoice date, currency and amount to pay), which is asked about whatever the count.

Live is the unique index's own predicate: not credited, not reversed. References are compared on their digits; one without a
digit is free text and is not looked for. The supplier is the supplier card: two cards of one legal entity are two suppliers
here, as they are to the index. Advisory only: no door refuses a reused reference.
"""

from collections.abc import Mapping
from typing import Any, Literal, NotRequired, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt
from api.bookkeeping.rows import pg_row, pg_value
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.invariants.reference_number import normalize_ocr_reference
from api.money import equal_ore
from api.supplier_invoices.attest_policy_read import read_rows
from api.supplier_invoices.display_figures import supplier_invoice_display_figures
from api.supplier_invoices.lifecycle_stages import SETTLED_SUPPLIER_INVOICE_STATUSES, load_open_payment_instructions, open_payment_marker

# From this many invoices on one reference, reuse is how the supplier invoices.
ROUTINE_REFERENCE_REUSE_FROM = 2
# Rows a reference lookup reads: the LIKE leaves the supplier's matches and little else.
REFERENCE_CANDIDATE_LIMIT = 200
# Rows one number can name: the live holder and the credited originals it re-issues.
HOLDER_CANDIDATE_LIMIT = 20

_LIVE = "company_id = CAST(:c AS uuid) AND supplier_id = CAST(:supplier AS uuid) AND status NOT IN ('credited', 'reversed')"
_COLUMNS = """id, supplier_invoice_number, arrival_number, invoice_date, total, currency, ore_rounding, status, payment_reference,
  registration_journal_entry_id, payment_journal_entry_id, paid_at, paid_amount, remaining_amount, due_date, bank_entered_at, is_credit_note"""


class RegisteredInvoicePayment(TypedDict):
  """Where the payment of an invoice a warning names stands: `paid_at` with 'paid' (None when not known), `paid_amount`
  with 'partially_paid'."""

  state: Literal["paid", "in_payment", "partially_paid", "unpaid"]
  paid_at: NotRequired[str | None]
  paid_amount: NotRequired[float]


class VoucherReference(TypedDict):
  journal_entry_id: str
  label: str


class RegisteredSupplierInvoice(TypedDict):
  """The invoice that already carries the number or the reference, as a warning names it."""

  id: str
  supplier_invoice_number: str | None  # None when the document carried none: arrival_number then names it
  arrival_number: int
  invoice_date: str
  total: float
  currency: str
  ore_rounding: bool | None
  status: str
  # The verifikat it is booked on: the registration, else the payment (under kontantmetoden the payment is the booking).
  voucher: VoucherReference | None
  payment: RegisteredInvoicePayment


class SupplierInvoiceReferenceReuse(TypedDict):
  invoice: RegisteredSupplierInvoice  # the newest other live invoice of the supplier that carries the reference
  count: int
  twin: RegisteredSupplierInvoice | None  # the newest one that is the same document again
  needs_acknowledgement: bool


class SupplierInvoiceDuplicateLookup(TypedDict):
  number: RegisteredSupplierInvoice | None
  reference: SupplierInvoiceReferenceReuse | None


class DuplicateNumberHolder(TypedDict):
  """details.existing of 409 SI_CREATE_DUPLICATE_INVOICE_NUMBER."""

  id: str
  supplier_invoice_number: str | None
  status: str
  credit_note_id: str | None  # its credit note when it was credited, so the dashboard can offer "undo crediting"
  paid_at: str | None
  remaining_amount: float | None
  voucher: VoucherReference | None


def reference_reuse_needs_acknowledgement(count: int) -> bool:
  """A reference on one other invoice is acknowledged; on more it is the supplier's normal."""
  return 0 < count < ROUTINE_REFERENCE_REUSE_FROM


def registered_invoice_payment(invoice: Mapping[str, Any], today: str | None = None) -> RegisteredInvoicePayment:
  """Where an invoice's payment stands (the invoice with its `open_payment`), from the rules the invoice list reads. A
  payment on its way is told before a part payment: what is left is being paid then, and must not be paid again."""
  if invoice["status"] == "paid":
    return {"state": "paid", "paid_at": pg_value(invoice.get("paid_at"))}
  if open_payment_marker(invoice, today) is not None:
    return {"state": "in_payment"}
  if invoice["status"] == "partially_paid":
    return {"state": "partially_paid", "paid_amount": pg_value(invoice.get("paid_amount")) or 0}
  return {"state": "unpaid"}


def _booked_on(row: Mapping[str, Any]) -> str | None:
  return row["registration_journal_entry_id"] or row["payment_journal_entry_id"]


def _voucher(entry: Mapping[str, Any] | None) -> VoucherReference | None:
  """A draft has no number yet: nothing to name."""
  return {"journal_entry_id": entry["id"], "label": format_voucher(entry)} if entry is not None and entry["voucher_number"] else None


def _currency_code(code: str | None) -> str:
  return (code or "SEK").strip().upper()


def _is_same_document_again(row: Mapping[str, Any], *, invoice_date: str, total: float, currency: str | None) -> bool:
  """An invoice that shares the reference and has the same invoice date, currency and amount to pay, to the öre: the
  amount the invoice list shows for it, which is the payable the editor shows for the one being registered."""
  code = _currency_code(row["currency"])
  figures = supplier_invoice_display_figures({"total": row["total"], "currency": code, "ore_rounding": row["ore_rounding"]})
  return row["invoice_date"] == invoice_date and code == _currency_code(currency) and equal_ore(figures["toPay"], total)


async def lookup_supplier_invoice_duplicates(
  session: AsyncSession,
  company_id: UUID | str,
  *,
  supplier_id: UUID | str,
  number: str | None = None,
  reference: str | None = None,
  invoice_date: str | None = None,
  total: float | None = None,
  currency: str | None = None,
  exclude_invoice_id: UUID | str | None = None,
) -> SupplierInvoiceDuplicateLookup:
  """Look the number and the reference up among the supplier's live invoices; either may be absent. With the reference, the
  invoice date and the amount to pay (both, or neither; `currency` SEK when not given) look for the same document among the
  invoices that share it. `exclude_invoice_id` is the invoice being registered when it is asked about after its row exists:
  never its own duplicate. A failed read raises."""
  number = (number or "").strip()
  digits = normalize_ocr_reference(reference)
  exclude = str(exclude_invoice_id) if exclude_invoice_id else None
  live = _LIVE + (" AND id <> CAST(:exclude AS uuid)" if exclude else "")
  params: dict[str, Any] = {"c": str(company_id), "supplier": str(supplier_id), **({"exclude": exclude} if exclude else {})}

  async def live_invoices(where: str, **extra: Any) -> list[dict[str, Any]]:
    # Amounts stay Decimal beside PostgREST's texts for ids and dates.
    found = await read_rows(session, f"SELECT {_COLUMNS} FROM supplier_invoices WHERE {live} AND {where}", {**params, **extra})
    return [{**pg_row(row), "total": row["total"]} for row in found]

  # The digits in order with anything between them: every reference that is equal on its digits, and few others.
  pattern = f"%{'%'.join(digits)}%"

  def shares_the_reference(row: Mapping[str, Any]) -> bool:
    # Under another number: the invoice with this number is the number's hit.
    return normalize_ocr_reference(row["payment_reference"]) == digits and (not number or row["supplier_invoice_number"] != number)

  holders = await live_invoices("supplier_invoice_number = :number LIMIT 1", number=number) if number else []
  candidates = (
    await live_invoices(
      "payment_reference LIKE :pattern ORDER BY invoice_date DESC, arrival_number DESC LIMIT :limit", pattern=pattern, limit=REFERENCE_CANDIDATE_LIMIT
    )
    if digits
    else []
  )
  number_row = holders[0] if holders else None
  sharing = [row for row in candidates if shares_the_reference(row)]
  reference_row = sharing[0] if sharing else None

  twin_row: dict[str, Any] | None = None
  if digits and invoice_date and total is not None:

    def is_twin(row: Mapping[str, Any]) -> bool:
      return shares_the_reference(row) and _is_same_document_again(row, invoice_date=invoice_date, total=total, currency=currency)

    twin_row = next((row for row in sharing if is_twin(row)), None)
    if twin_row is None and len(candidates) >= REFERENCE_CANDIDATE_LIMIT:
      # The candidates stop at the newest few hundred: a twin older than them is looked for on its own invoice date.
      on_the_date = await live_invoices(
        "invoice_date = CAST(CAST(:day AS text) AS date) AND payment_reference LIKE :pattern ORDER BY arrival_number DESC LIMIT :limit",
        day=invoice_date,
        pattern=pattern,
        limit=REFERENCE_CANDIDATE_LIMIT,
      )
      twin_row = next((row for row in on_the_date if is_twin(row)), None)

  named_rows = [row for row in (number_row, reference_row, twin_row) if row is not None]
  voucher_ids = [entry_id for row in named_rows if (entry_id := _booked_on(row))]
  vouchers: dict[str, dict[str, Any]] = {}
  if voucher_ids:
    entries = await read_rows(
      session,
      "SELECT id, voucher_series, voucher_number FROM journal_entries WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))",
      {"c": str(company_id), "ids": voucher_ids},
    )
    vouchers = {str(entry["id"]): pg_row(entry) for entry in entries}
  # What a payment instruction may still cover: a settled invoice has nothing left to pay.
  open_payments = await load_open_payment_instructions(
    session, company_id, [row["id"] for row in named_rows if row["status"] not in SETTLED_SUPPLIER_INVOICE_STATUSES]
  )

  def named(row: dict[str, Any]) -> RegisteredSupplierInvoice:
    return {
      "id": row["id"],
      "supplier_invoice_number": row["supplier_invoice_number"],
      "arrival_number": row["arrival_number"],
      "invoice_date": row["invoice_date"],
      "total": pg_value(row["total"]),
      "currency": row["currency"] if row["currency"] is not None else "SEK",
      "ore_rounding": row["ore_rounding"],
      "status": row["status"],
      "voucher": _voucher(vouchers.get(_booked_on(row) or "")),
      "payment": registered_invoice_payment({**row, "open_payment": open_payments.get(row["id"])}),
    }

  return {
    "number": named(number_row) if number_row is not None else None,
    "reference": {
      "invoice": named(reference_row),
      "count": len(sharing),
      "twin": named(twin_row) if twin_row is not None else None,
      "needs_acknowledgement": twin_row is not None or reference_reuse_needs_acknowledgement(len(sharing)),
    }
    if reference_row is not None
    else None,
  }


async def read_duplicate_number_holder(
  session: AsyncSession, company_id: UUID | str, supplier_id: UUID | str, number: str | None
) -> DuplicateNumberHolder | None:
  """The invoice that holds the number a registration was refused for, read after the unique index refused the insert, as
  every door answers it: whether it is paid already, and the verifikat it is on. None when the row is gone (deleted between
  the refused insert and this read); a failed read answers the same."""
  # A registration without a number cannot meet the index.
  if not number:
    return None
  company = str(company_id)
  found = await attempt(
    session,
    """SELECT id, supplier_invoice_number, status, paid_at, remaining_amount, registration_journal_entry_id, payment_journal_entry_id
         FROM supplier_invoices
        WHERE company_id = CAST(:c AS uuid) AND supplier_id = CAST(:supplier AS uuid) AND supplier_invoice_number = :number LIMIT :limit""",
    {"c": company, "supplier": str(supplier_id), "number": number, "limit": HOLDER_CANDIDATE_LIMIT},
  )
  rows = [pg_row(row) for row in found.rows]
  # The index's holder is the live one: a credited original of a re-issue carries the same number.
  row = next((r for r in rows if r["status"] not in ("credited", "reversed")), rows[0] if rows else None)
  if row is None:
    return None

  credit_note_id: str | None = None
  if row["status"] == "credited":
    credit_notes = await attempt(
      session,
      """SELECT id FROM supplier_invoices
          WHERE company_id = CAST(:c AS uuid) AND credited_invoice_id = CAST(:id AS uuid) AND is_credit_note LIMIT 2""",
      {"c": company, "id": row["id"]},
    )
    # `.maybeSingle()`: several rows is an error, read as none.
    credit_note_id = str(credit_notes.rows[0]["id"]) if len(credit_notes.rows) == 1 else None

  voucher: VoucherReference | None = None
  if entry_id := _booked_on(row):
    entry = await attempt(
      session,
      "SELECT id, voucher_series, voucher_number FROM journal_entries WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid)",
      {"c": company, "id": entry_id},
    )
    voucher = _voucher(pg_row(entry.first)) if entry.first is not None else None

  return {
    "id": row["id"],
    "supplier_invoice_number": row["supplier_invoice_number"],
    "status": row["status"],
    "credit_note_id": credit_note_id,
    "paid_at": row["paid_at"],
    "remaining_amount": row["remaining_amount"],
    "voucher": voucher,
  }
