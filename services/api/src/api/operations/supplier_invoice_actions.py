# ruff: noqa: E501 (the operations' prose, verbatim)
"""Supplier invoice actions outside create, approve, book, pay and credit (port of src/lib/operations/supplier-invoice-actions.ts): delete an
unbooked invoice, undo a credit, change the header (numbers, dates, reference, notes), move one line to another account (inline rättelse of
the registration verifikat), and the "inlagd i banken" mark. The rules live in api.supplier_invoices.manage, update_header and item_account,
shared with the dashboard routes under /supplier-invoices/{id}.

MCP: delete, uncredit, the header change and the line move stage for approval. The header change has no v1 binding of its own: the
hand-written PATCH /supplier-invoices/{id} is its v1 door (it keeps a narrower public contract) and calls the same service. The bank mark is
v1 only: it books nothing, and an agent that paid an invoice records the payment instead (mark-paid or the bank match).
"""

from typing import Annotated, Any

from pydantic import Field

from api.common.api_schemas._shared import IsoDate
from api.common.api_schemas.invoices import OptionalIsoDateOrEmpty
from api.common.api_schemas.purchasing import SupplierInvoiceNumber
from api.common.invariants.zod import AccountNumberSchema
from api.common.zod import OMIT, ZBool, ZMoney, ZNumber, ZodModel, ZString, ZTrue, js_trim, uuid
from api.operations.books import books_context, books_outcome
from api.operations.types import (
  Fields,
  Operation,
  OperationContext,
  OperationDocs,
  OperationHttpBinding,
  OperationMcpBinding,
  OperationOutcome,
  OperationStage,
  fixed_title,
)
from api.supplier_invoices.item_account import move_supplier_invoice_item_account
from api.supplier_invoices.manage import delete_supplier_invoice, set_supplier_invoice_bank_entered, uncredit_supplier_invoice
from api.supplier_invoices.update_header import update_supplier_invoice_header

type _Uuid = Annotated[ZString, uuid()]

_META: Fields = {"request_id": "req_…", "api_version": "2026-05-12"}


class SupplierInvoiceInput(ZodModel):
  supplier_invoice_id: _Uuid = Field(description="The supplier invoice id, from GET /supplier-invoices.")


class SupplierInvoiceState(ZodModel):
  supplier_invoice_id: _Uuid
  arrival_number: ZNumber | None
  supplier_invoice_number: ZString | None
  status: ZString
  invoice_date: ZString
  due_date: ZString | None
  currency: ZString
  total: ZMoney
  remaining_amount: ZMoney | None
  registration_journal_entry_id: _Uuid | None


_STATE_COLUMNS = [name for name in SupplierInvoiceState.model_fields if name != "supplier_invoice_id"]


def _to_state(row: Fields) -> Fields:
  return {"supplier_invoice_id": row["id"], **{column: row.get(column) for column in _STATE_COLUMNS}}


class SupplierInvoiceDeletedOutput(ZodModel):
  supplier_invoice_id: _Uuid
  deleted: ZTrue


async def _delete(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return books_outcome(await delete_supplier_invoice(books_context(ctx), input_["supplier_invoice_id"], dry_run=dry_run))


class UncreditInput(ZodModel):
  supplier_invoice_id: _Uuid = Field(description="The ORIGINAL (credited) supplier invoice id, not the credit note.")


class UncreditOutput(ZodModel):
  supplier_invoice: SupplierInvoiceState
  reversal_entry_id: _Uuid | None = Field(description="The storno verifikat, when the credit note had a posted one.")
  reversed_credit_note_id: _Uuid | None
  changed: ZBool = Field(description="False when the invoice was not credited (nothing done).")


async def _uncredit(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  outcome = await uncredit_supplier_invoice(books_context(ctx), input_["supplier_invoice_id"], dry_run=dry_run)
  return books_outcome(outcome, lambda data: {**data, "supplier_invoice": _to_state(data["supplier_invoice"])})


class SupplierInvoiceHeaderInput(SupplierInvoiceInput):
  due_date: IsoDate = Field(default=OMIT, description="New due date, YYYY-MM-DD.")
  payment_reference: ZString = Field(default=OMIT, description="OCR or other payment reference.")
  notes: ZString = OMIT
  delivery_date: OptionalIsoDateOrEmpty = Field(default=OMIT, description="Delivery date, YYYY-MM-DD.")
  invoice_date: IsoDate = Field(default=OMIT, description="Only while the invoice has no registration verifikat.")
  supplier_invoice_number: SupplierInvoiceNumber = Field(
    default=OMIT, description="The supplier's own invoice number. Only while the invoice has no registration verifikat."
  )


class SupplierInvoiceHeaderOutput(SupplierInvoiceState):
  delivery_date: ZString | None
  payment_reference: ZString | None
  notes: ZString | None


# What the header change reads and answers: the header, and the columns its rules need.
_RULE_COLUMNS = ("is_credit_note", "is_self_billed", "approved_at")
_HEADER_COLUMNS = ", ".join(
  (
    *("id", "arrival_number", "supplier_invoice_number", "invoice_date", "due_date", "delivery_date", "payment_reference", "notes", "status"),
    *("currency", "total", "remaining_amount", "registration_journal_entry_id"),
    *_RULE_COLUMNS,
  )
)


def _to_header_state(row: Fields) -> Fields:
  """The stored row under the qualified id, without the columns only the rules read."""
  return {"supplier_invoice_id": row["id"], **{key: value for key, value in row.items() if key not in ("id", *_RULE_COLUMNS)}}


async def _update(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  patch = {key: value for key, value in input_.items() if key != "supplier_invoice_id"}
  outcome = await update_supplier_invoice_header(books_context(ctx), input_["supplier_invoice_id"], patch, dry_run=dry_run, columns=_HEADER_COLUMNS)
  if outcome.ok and outcome.dry_run:
    return OperationOutcome(ok=True, dry_run=True, preview=_to_header_state(outcome.preview))
  return books_outcome(outcome, _to_header_state)


def _update_title(_input: Fields, preview: Fields | None = None) -> str:
  shown = preview or {}
  number: Any = shown.get("supplier_invoice_number")
  if number is None:
    number = f"ankomst {shown['arrival_number']}" if shown.get("arrival_number") is not None else ""
  return js_trim(f"Ändra leverantörsfaktura {number}")


class ItemAccountInput(SupplierInvoiceInput):
  supplier_invoice_item_id: _Uuid = Field(description="The line id (items[].id from GET /supplier-invoices/{id}?expand=items).")
  account_number: AccountNumberSchema = Field(description='The BAS account to move the line to, as a string, e.g. "6550".')


class ItemAccountOutput(ZodModel):
  changed: ZBool = Field(description="False when the line was already on that account.")
  corrected: ZBool = Field(default=OMIT, description="True when the registration verifikat was corrected inline.")


async def _update_item_account(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  outcome = await move_supplier_invoice_item_account(
    books_context(ctx), input_["supplier_invoice_id"], input_["supplier_invoice_item_id"], input_["account_number"], dry_run=dry_run
  )
  return books_outcome(outcome)


def _item_account_title(input_: Fields, _preview: Fields | None = None) -> str:
  return f"Flytta leverantörsfakturarad till konto {input_['account_number']}"


class BankEnteredInput(SupplierInvoiceInput):
  entered: ZBool = Field(description="true marks the invoice as entered in the bank, false clears the mark.")


class BankEnteredOutput(ZodModel):
  supplier_invoice_id: _Uuid
  bank_entered_at: ZString | None


async def _mark_bank_entered(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  outcome = await set_supplier_invoice_bank_entered(books_context(ctx), input_["supplier_invoice_id"], input_["entered"], dry_run=dry_run)
  return books_outcome(outcome, lambda row: {"supplier_invoice_id": row["id"], "bank_entered_at": row["bank_entered_at"]})


SUPPLIER_INVOICES_DELETE = Operation(
  id="supplier-invoices.delete",
  kind="write",
  scope="suppliers:write",
  risk="medium",
  reversible=False,
  docs=OperationDocs(
    summary="Delete an unbooked, unpaid supplier invoice (no verifikat, no payment).",
    description="Removes a supplier invoice that never reached the books: status registered, approved or overdue, no registration verifikat, no payment, no accrual schedule and no payment-batch row. Its lines go with it. A booked invoice is never deleted: withdraw it with a credit note (POST /supplier-invoices/{id}/credit), which keeps both verifikat in the audit trail (BFL 5 kap 5 §). Idempotent. Dry-runnable.",
    use_when="A supplier invoice was registered by mistake (a duplicate, the wrong company, a quote) under defer_invoice_booking or kontantmetoden, so no verifikat exists yet.",
    do_not_use_for="Booked invoices (credit them), credit notes (undo the credit on the original: POST /supplier-invoices/{id}/uncredit) or discarding an inbox item (DELETE /inbox-items/{id}).",
    pitfalls=(
      "An invoice with a registration verifikat, a payment or an accrual schedule answers 400 SI_DELETE_HAS_BOOKING with details.reason (registration_journal_entry, payments, accrual_schedule).",
      "A credit note answers 400 SI_DELETE_CREDIT_NOTE; paid, partially paid or credited invoices answer 400 SI_DELETE_INVALID_STATUS.",
      "An invoice in a payment batch (even a cancelled one) answers 409 SI_DELETE_IN_PAYMENT_BATCH: the batch rows document the payment instruction.",
      "An invoice that bank matching ever suggested or linked a bank transaction for answers 409 SI_DELETE_HAS_MATCH_HISTORY: the payment match log is append-only and keeps its reference.",
      "The ankomstnummer the invoice held is not reused.",
    ),
    example={"response": {"data": {"supplier_invoice_id": "3b4c…", "deleted": True}, "meta": _META}},
  ),
  input=SupplierInvoiceInput,
  output=SupplierInvoiceDeletedOutput,
  error_codes=(
    "SI_NOT_FOUND",
    "SI_DELETE_CREDIT_NOTE",
    "SI_DELETE_INVALID_STATUS",
    "SI_DELETE_HAS_BOOKING",
    "SI_DELETE_IN_PAYMENT_BATCH",
    "SI_DELETE_HAS_MATCH_HISTORY",
  ),
  http=OperationHttpBinding(method="DELETE", path="/api/v1/companies/:companyId/supplier-invoices/:id", path_params={"id": "supplier_invoice_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_delete_supplier_invoice",
    title="Delete Supplier Invoice",
    description="Stage deleting an unbooked, unpaid supplier invoice (no verifikat, payment, accrual or payment batch). Refused for credit notes and anything booked: credit a booked invoice instead.",
    keywords=(
      "ta bort leverantörsfaktura",
      "radera leverantörsfaktura",
      "felregistrerad leverantörsfaktura",
      "dubblett leverantörsfaktura",
    ),
    stage=OperationStage(pending_type="delete_supplier_invoice", title=fixed_title("Ta bort leverantörsfaktura")),
  ),
  run=_delete,
)


SUPPLIER_INVOICES_UNCREDIT = Operation(
  id="supplier-invoices.uncredit",
  kind="write",
  scope="suppliers:write",
  risk="high",
  reversible=False,
  docs=OperationDocs(
    summary="Undo the credit of a supplier invoice (\"Ångra kreditering\"): storno the credit note's verifikat and restore the invoice.",
    description="For an original supplier invoice with status credited: posts a storno cancelling the live credit note's verifikat (dated on that verifikat's date, never an edit or delete), marks the credit note reversed (the row is kept for the archive and the ankomstnummer series), and restores the original's status and remaining amount from its payments (paid, partially_paid, overdue, approved when it was attested, else registered, where it waits for attest again). The invoice can be credited again afterwards. An original that is not credited is an idempotent no-op (changed=false); a credit note's own id is refused. Dry-runnable: the preview names the storno and the restored status.",
    use_when="A supplier invoice was credited by mistake and the credit should be taken back.",
    do_not_use_for="Crediting an invoice (POST /supplier-invoices/{id}/credit), deleting an unbooked invoice (DELETE /supplier-invoices/{id}) or reversing an arbitrary verifikat.",
    pitfalls=(
      "Pass the ORIGINAL invoice id, not the credit note's: a credit note's id answers 400 SI_UNCREDIT_CREDIT_NOTE, on a dry run too. details.credited_invoice_id names its original; when it is null the credit note is linked to none and its credit cannot be undone here, so ask the person instead of picking an original. A credit note whose details.credit_note_status is reversed is already undone.",
      "The credit note's verifikat must lie in an open, unlocked period: otherwise the dry run answers 400 PERIOD_LOCKED and the commit 400 SI_UNCREDIT_FAILED.",
      "Once the underlag the credit released is booked again (another live supplier invoice, or a posted verifikat holding a copy), the undo answers 409 SI_UNCREDIT_REGISTERED_AGAIN with details.supplier_invoice_id or details.journal_entry_id: undone, the credit would book the purchase twice.",
      "A credit verifikat already reversed by hand is fine: the row cleanup still runs and reversal_entry_id is null.",
    ),
    example={
      "response": {
        "data": {
          "supplier_invoice": {
            "supplier_invoice_id": "3b4c…",
            "arrival_number": 118,
            "supplier_invoice_number": "55012",
            "status": "approved",
            "invoice_date": "2026-09-03",
            "due_date": "2026-10-03",
            "currency": "SEK",
            "total": 6250,
            "remaining_amount": 6250,
            "registration_journal_entry_id": "6d7e…",
          },
          "reversal_entry_id": "9a8b…",
          "reversed_credit_note_id": "5c6d…",
          "changed": True,
        },
        "meta": _META,
      }
    },
  ),
  input=UncreditInput,
  output=UncreditOutput,
  error_codes=(
    "SI_NOT_FOUND",
    "SI_UNCREDIT_CREDIT_NOTE",
    "SI_UNCREDIT_REGISTERED_AGAIN",
    "PERIOD_LOCKED",
    "SI_UNCREDIT_FAILED",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/supplier-invoices/:id/uncredit", path_params={"id": "supplier_invoice_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_uncredit_supplier_invoice",
    title="Uncredit Supplier Invoice",
    description="Stage undoing a supplier invoice credit: a storno cancels the credit note's verifikat, the credit note is kept as reversed and the original is restored from its payments. Pass the original invoice id; a credit note's id is refused. No-op when the original is not credited.",
    keywords=(
      "ångra kreditering",
      "ångra kreditfaktura",
      "återställ leverantörsfaktura",
      "felaktig kreditering",
    ),
    stage=OperationStage(pending_type="uncredit_supplier_invoice", title=fixed_title("Ångra kreditering av leverantörsfaktura")),
  ),
  run=_uncredit,
)


SUPPLIER_INVOICES_UPDATE = Operation(
  id="supplier-invoices.update",
  kind="write",
  scope="suppliers:write",
  # Medium although nothing is booked: the due date and the payment reference decide when and with which reference the invoice is paid.
  risk="medium",
  reversible=True,
  docs=OperationDocs(
    summary="Change the header of an unpaid supplier invoice: number, dates, payment reference, notes.",
    description="Changes the header of a supplier invoice that is still unsettled (registered, approved or overdue): due_date, delivery_date, payment_reference, notes, and, while no registration verifikat exists, invoice_date and supplier_invoice_number. Never an amount, an account or a line, and never a journal entry: once the registration verifikat is posted, invoice_date and supplier_invoice_number are on it and are refused here. The overdue label follows the new due date at once. Dry-runnable: the preview answers the resulting header with `changes` (each changed field, from and to).",
    use_when="The due date, the OCR or payment reference, the delivery date or the notes of an unpaid supplier invoice are wrong or missing, e.g. a reading that found no due date and fell back on invoice date + 30 days.",
    do_not_use_for="Amounts, VAT or lines (credit the invoice and register a new one), the account of a line (gnubok_update_supplier_invoice_item_account), paid, credited or reversed invoices, or the date and number of a booked invoice (correct the verifikat: gnubok_correct_entry).",
    pitfalls=(
      "A paid, partially paid, credited or reversed invoice answers 400 SI_EDIT_INVALID_STATUS.",
      "invoice_date or supplier_invoice_number on an invoice with a registration verifikat answers 400 SI_EDIT_VERIFIKAT_LOCKED with details.fields and details.journal_entry_id. Resending the stored value is accepted.",
      "An issued self-billing invoice keeps its number and date: 409 SI_SELF_BILL_IMMUTABLE.",
      "At least one field beside supplier_invoice_id is required: otherwise 400 VALIDATION_ERROR.",
      "A payment, attest or booking that lands between staging and approval answers 409 SI_EDIT_CONFLICT (or SI_EDIT_VERIFIKAT_LOCKED): read the invoice again and stage anew.",
    ),
    example={
      "request": {"due_date": "2026-10-15"},
      "response": {
        "data": {
          "due_date": "2026-10-15",
          "supplier_invoice_id": "3b4c…",
          "arrival_number": 118,
          "supplier_invoice_number": "55012",
          "status": "approved",
          "invoice_date": "2026-09-03",
          "delivery_date": None,
          "payment_reference": "5501200018",
          "notes": None,
          "currency": "SEK",
          "total": 6250,
          "remaining_amount": 6250,
          "registration_journal_entry_id": "6d7e…",
        },
        "meta": _META,
      },
    },
  ),
  input=SupplierInvoiceHeaderInput,
  output=SupplierInvoiceHeaderOutput,
  error_codes=(
    "SI_NOT_FOUND",
    "VALIDATION_ERROR",
    "SI_EDIT_INVALID_STATUS",
    "SI_SELF_BILL_IMMUTABLE",
    "SI_EDIT_VERIFIKAT_LOCKED",
    "SI_EDIT_CONFLICT",
  ),
  mcp=OperationMcpBinding(
    name="gnubok_update_supplier_invoice",
    title="Update Supplier Invoice",
    description="Stage a change to the header of an unpaid supplier invoice: due_date, payment_reference, notes, delivery_date. invoice_date and supplier_invoice_number only before the registration verifikat exists. Never amounts, accounts or lines; books nothing.",
    keywords=(
      "ändra förfallodatum",
      "förfallodag leverantörsfaktura",
      "ändra leverantörsfaktura",
      "uppdatera leverantörsfaktura",
      "ocr leverantörsfaktura",
      "betalningsreferens",
      "update supplier invoice",
      "due date",
    ),
    stage=OperationStage(pending_type="update_supplier_invoice", title=_update_title),
  ),
  run=_update,
)


SUPPLIER_INVOICES_UPDATE_ITEM_ACCOUNT = Operation(
  id="supplier-invoices.update-item-account",
  kind="write",
  scope="suppliers:write",
  risk="high",
  reversible=True,
  docs=OperationDocs(
    summary="Move one supplier-invoice line to another account, correcting the registration verifikat inline.",
    description="Changes the account of one line on an unsettled supplier invoice (registered, approved, overdue). When the invoice has a posted registration verifikat, the same verifikat is corrected inside itself through the inline rättelse (the old line is struck and replaced, split when the verifikat carries one line per account), logged with who and when (BFL 5 kap 5 §); that is only allowed in an open, unlocked period. Without a verifikat only the line changes. A standard BAS account missing from the chart is added. Idempotent. Dry-runnable: the preview carries the planned rättelse lines.",
    use_when="A supplier invoice line was booked on the wrong cost account (e.g. 6580 instead of 6550) and the period is still open.",
    do_not_use_for="Settled invoices (paid, credited), locked or closed periods (storno through POST /journal-entries/{id}/reverse and a new verifikat), or changing amounts or VAT.",
    pitfalls=(
      "A settled invoice answers 409 SI_ITEM_ACCOUNT_SETTLED.",
      "A locked or closed period answers 409 JOURNAL_RATTELSE_PERIOD_LOCKED: past a lock, storno is the only lawful correction.",
      "When the verifikat was already corrected by hand and holds no matching line on the old account, the answer is 409 SI_ITEM_ACCOUNT_NO_MATCHING_LINE and nothing changes.",
      "A foreign-currency line moves the kronor the registration booked (the line at the invoice's stored rate); an invoice without that rate answers 409 SI_ITEM_ACCOUNT_FX_RATE_UNKNOWN and nothing changes.",
      'account_number is a STRING ("6550"), never a number.',
    ),
    example={"request": {"account_number": "6550"}, "response": {"data": {"changed": True, "corrected": True}, "meta": _META}},
  ),
  input=ItemAccountInput,
  output=ItemAccountOutput,
  error_codes=(
    "SI_NOT_FOUND",
    "SI_ITEM_NOT_FOUND",
    "SI_ITEM_ACCOUNT_SETTLED",
    "SI_ITEM_ACCOUNT_NO_MATCHING_LINE",
    "SI_ITEM_ACCOUNT_FX_RATE_UNKNOWN",
    "SI_REVERSE_CHARGE_ACCOUNT",
    "JOURNAL_RATTELSE_PERIOD_LOCKED",
    "JOURNAL_RATTELSE_REFUSED",
    "SI_ITEM_ACCOUNT_UPDATE_FAILED",
  ),
  http=OperationHttpBinding(
    method="PATCH",
    path="/api/v1/companies/:companyId/supplier-invoices/:id/items/:itemId",
    path_params={"id": "supplier_invoice_id", "itemId": "supplier_invoice_item_id"},
  ),
  mcp=OperationMcpBinding(
    name="gnubok_update_supplier_invoice_item_account",
    title="Move Supplier Invoice Line",
    description="Stage moving one supplier invoice line to another account. A posted registration verifikat is corrected inline in the same verifikat (open, unlocked period only; storno otherwise). Refused for settled invoices.",
    keywords=(
      "byt konto leverantörsfaktura",
      "fel konto",
      "flytta rad",
      "rätta konto",
      "omkontering",
    ),
    stage=OperationStage(pending_type="update_supplier_invoice_item_account", title=_item_account_title),
  ),
  run=_update_item_account,
)


SUPPLIER_INVOICES_MARK_BANK_ENTERED = Operation(
  id="supplier-invoices.mark-bank-entered",
  kind="write",
  scope="suppliers:write",
  risk="low",
  reversible=True,
  docs=OperationDocs(
    summary='Mark a supplier invoice as entered in the internet bank ("inlagd i banken"), or clear the mark.',
    description="Records that the payment was entered in the bank by hand, so the invoice stops showing as waiting to be paid. A mark, not a payment: it books nothing and changes no amount or status; the payment is still recorded by :mark-paid or the bank match, and the mark clears itself when one of those lands. entered=true needs an unpaid, payable invoice (approved, overdue, partially_paid, and registered where the company has no attest step: kontantmetoden, or no attest policy on; never a credit note); entered=false clears it in any status. Marking an already marked invoice keeps the first timestamp. Idempotent. Dry-runnable.",
    use_when="The user paid the invoice by typing it into the internet bank (not through a betalfil) and wants the list to say so until the bank transaction arrives.",
    do_not_use_for="Recording the payment itself (POST /supplier-invoices/{id}/mark-paid) or payment batches (betalfil).",
    pitfalls=(
      "A registered invoice still waiting for attest (faktureringsmetoden with the attest policy on), a paid or credited invoice, or a credit note, answers 400 SI_BANK_ENTERED_NOT_PAYABLE with details.currentStatus.",
      "details.reason race means a payment landed between the read and the write: reload.",
    ),
    example={
      "request": {"entered": True},
      "response": {"data": {"supplier_invoice_id": "3b4c…", "bank_entered_at": "2026-09-06T10:00:00.000Z"}, "meta": _META},
    },
  ),
  input=BankEnteredInput,
  output=BankEnteredOutput,
  error_codes=(
    "SI_NOT_FOUND",
    "SI_BANK_ENTERED_NOT_PAYABLE",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/supplier-invoices/:id/bank-entered", path_params={"id": "supplier_invoice_id"}),
  run=_mark_bank_entered,
)

SUPPLIER_INVOICE_ACTION_OPERATIONS = (
  SUPPLIER_INVOICES_DELETE,
  SUPPLIER_INVOICES_UNCREDIT,
  SUPPLIER_INVOICES_UPDATE,
  SUPPLIER_INVOICES_UPDATE_ITEM_ACCOUNT,
  SUPPLIER_INVOICES_MARK_BANK_ENTERED,
)
