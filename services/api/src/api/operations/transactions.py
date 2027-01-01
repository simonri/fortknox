# ruff: noqa: E501 (the operations' prose, verbatim)
"""Bank transaction operations (port of src/lib/operations/transactions.ts): delete an unbooked row typed in by hand, edit the working title
or move a row to another cash account, fill in a missing SEK rate, link a row to an already-posted verifikat, allocate one payment across N
invoices, and book many rows as one samlingsverifikat.

The link, the allocation and the bulk booking are also the MCP tools gnubok_link_transaction_to_journal_entry, gnubok_match_batch_allocate and
gnubok_bulk_book_transactions, which stage the same input and whose approval runs the same run. The rules live in the services the dashboard
routes call: api.transactions.manage, link_journal_entry, match_batch and bulk_book.
"""

from collections.abc import Mapping, Sequence
from typing import Annotated, Any, Literal

from pydantic import Field

from api.api_keys.scope_catalog import ApiKeyScope
from api.api_keys.service import has_scope
from api.bookkeeping.feed_row_coverage import covered_day_reason
from api.bookkeeping.rows import pg_row
from api.cash_accounts.card_ledger import CASH_OR_CARD_LEDGER_PATTERN
from api.common.api_schemas.banking import BulkBookSchema, LinkTransactionJournalEntrySchema, MatchBatchSchema
from api.common.error_entry import StructuredErrorRemediation
from api.common.format import format_amount
from api.common.js_error import js_str
from api.common.js_json import js_stringify
from api.common.refusal import coded_refusal
from api.common.structured_errors import get_error_entry
from api.common.zod import OMIT, RefineCtx, ZBool, ZInt, ZMoney, ZNumber, ZodModel, ZString, ZTrue, max_len, min_len, regex, safe_parse, trim, uuid, zod_refine
from api.invoices.already_explained_guard import DUPLICATE_CHECK_FAILED_NOTE, describe_explaining_set
from api.operations.types import (
  Fields,
  Operation,
  OperationContext,
  OperationDocs,
  OperationHttpBinding,
  OperationMcpBinding,
  OperationOutcome,
  OperationStage,
  OperationStageExtras,
)
from api.transactions.bulk_book import bulk_book_transactions
from api.transactions.link_journal_entry import link_transaction_to_journal_entry
from api.transactions.manage import delete_transaction, refresh_transaction_exchange_rate, update_transaction
from api.transactions.match_batch import match_transaction_batch
from api.transactions.operation_context import OperationContext as TransactionContext
from api.transactions.payments.order_signed_payment import check_bank_held_payments, with_bank_held_payment_warnings

type _Uuid = Annotated[ZString, uuid()]
type _PaidStatus = Literal["paid", "partially_paid"]

_META = {"request_id": "req_…", "api_version": "2026-05-12"}


def _transaction_context(ctx: OperationContext) -> TransactionContext:
  return TransactionContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user_id, log=ctx.log)


def _picked(source: Mapping[str, Any], *keys: str) -> Fields:
  """The keys the source has: a key it lacks is left out of the answer, as JSON leaves out undefined."""
  return {key: source[key] for key in keys if key in source}


def _text(value: Any) -> str:
  """String(value ?? '')."""
  return "" if value is None else js_str(value)


class TransactionInput(ZodModel):
  transaction_id: _Uuid = Field(description="The bank transaction id (transaction_id from GET /transactions).")


class DeletedOutput(ZodModel):
  transaction_id: _Uuid
  deleted: ZTrue


async def _delete(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return await delete_transaction(_transaction_context(ctx), input_["transaction_id"], dry_run=dry_run)


TRANSACTIONS_DELETE = Operation(
  id="transactions.delete",
  kind="write",
  scope="transactions:write",
  risk="medium",
  reversible=False,
  docs=OperationDocs(
    summary="Delete an unbooked transaction that was added by hand (e.g. a duplicate you created).",
    description="Hard-deletes one transaction the company created in Fortknox (manual entry or POST /transactions/ingest). Bank-synced and bank-file rows are an external record of money that moved and are never deleted: ignore them (POST /transactions/{id}/ignore). A booked or matched row is räkenskapsinformation and is never deleted either: unlink it or reverse (storno) its verifikat. Idempotent. Dry-runnable.",
    use_when="A manually added or API-ingested row is a mistake or a duplicate and has not been booked.",
    do_not_use_for="Rows from the bank feed or a bank file (POST /transactions/{id}/ignore), booked rows (unlink, or reverse the verifikat), or undoing a whole bank file (POST /imports/bank/{id}/undo).",
    pitfalls=[
      "A booked or matched row returns 409 TRANSACTION_DELETE_BOOKED.",
      "A bank-synced or file-imported row returns 409 TRANSACTION_DELETE_IMPORTED: ignore it instead.",
      "A row with payment match history returns 409 TRANSACTION_DELETE_HAS_AUDIT_TRAIL at commit (the history is append-only); the dry run cannot see it.",
    ],
    example={"response": {"data": {"deleted": True, "transaction_id": "a8f1…"}, "meta": _META}},
  ),
  input=TransactionInput,
  output=DeletedOutput,
  error_codes=(
    "TX_CATEGORIZE_TX_NOT_FOUND",
    "TRANSACTION_DELETE_BOOKED",
    "TRANSACTION_DELETE_IMPORTED",
    "TRANSACTION_DELETE_HAS_AUDIT_TRAIL",
    "TRANSACTION_DELETE_FAILED",
  ),
  http=OperationHttpBinding(method="DELETE", path="/api/v1/companies/:companyId/transactions/:id", path_params={"id": "transaction_id"}),
  run=_delete,
)


class UpdateTransactionInput(TransactionInput):
  description: Annotated[ZString, trim(), min_len(1, "Title cannot be empty"), max_len(500)] = Field(
    default=OMIT, description="New working title (1-500 characters)."
  )
  account_number: Annotated[ZString, regex(CASH_OR_CARD_LEDGER_PATTERN, "Expected a BAS 19xx bank account or a company card account number")] = Field(
    default=OMIT, description='Target cash account by its ledger account: BAS 19xx, e.g. "1931", or a company card\'s account for a row on a card.'
  )

  @zod_refine
  def _changes_something(self) -> None:
    ctx = RefineCtx()
    if self.description is None and self.account_number is None:
      ctx.add("Send description, account_number, or both.")
    ctx.done()


class UpdatedOutput(ZodModel):
  id: _Uuid
  description: ZString | None
  title_edited_at: ZString | None
  cash_account_id: _Uuid | None


async def _update(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return await update_transaction(_transaction_context(ctx), input_["transaction_id"], _picked(input_, "description", "account_number"), dry_run=dry_run)


TRANSACTIONS_UPDATE = Operation(
  id="transactions.update",
  kind="write",
  scope="transactions:write",
  risk="low",
  reversible=True,
  docs=OperationDocs(
    summary="Edit an unbooked transaction: its working title, or which bank account it belongs to.",
    description="description replaces the working title (the bank's original stays in original_description; sending it back restores the \"not edited\" state). account_number (a BAS 19xx account of one of the company's cash accounts, as a string) moves the row to that account, for rows that landed on the wrong account or on none; a disabled, unconnected target is turned back on. Only rows that are neither booked nor matched. Idempotent. Dry-runnable.",
    use_when="A bank label is cryptic and the user wants a readable title before booking, or a row sits under the wrong bank account and can never be reconciled there.",
    do_not_use_for="Booked rows (reverse the verifikat and rebook), changing the amount or date (bank data is never edited), or categorizing (POST /transactions/{id}/categorize).",
    pitfalls=[
      "Send at least one of description or account_number.",
      "A booked or matched row returns 409 TRANSACTION_TITLE_LOCKED (title) or TRANSACTION_MOVE_BOOKED (move); a row bulk-booked into a samlingsverifikat also returns TRANSACTION_MOVE_BOOKED for a move.",
      "account_number is a STRING like \"1931\", never a number; an account that is not one of the company's cash accounts returns 404 TRANSACTION_MOVE_UNKNOWN_ACCOUNT, one in another currency 400 TRANSACTION_MOVE_CURRENCY_MISMATCH.",
      "A row never moves between a bank account and a company card (400 TRANSACTION_MOVE_KIND_MISMATCH): a card stores purchases with the opposite sign of its statement; undo the import and import the file to the right account.",
      "A bank-feed row cannot move onto another bank account's cash account: 409 TRANSACTION_MOVE_OTHER_BANK_ACCOUNT names the account it was fetched from. To put a whole bank account on another ledger account, change it in the bank settings.",
    ],
    example={
      "request": {"description": "Lunch med kund"},
      "response": {
        "data": {"cash_account_id": "7f3a…", "description": "Lunch med kund", "id": "a8f1…", "title_edited_at": "2026-06-01T10:00:00Z"},
        "meta": _META,
      },
    },
  ),
  input=UpdateTransactionInput,
  output=UpdatedOutput,
  error_codes=(
    "TX_CATEGORIZE_TX_NOT_FOUND",
    "TRANSACTION_TITLE_LOCKED",
    "TRANSACTION_MOVE_BOOKED",
    "TRANSACTION_MOVE_UNKNOWN_ACCOUNT",
    "TRANSACTION_MOVE_KIND_MISMATCH",
    "TRANSACTION_MOVE_CURRENCY_MISMATCH",
    "TRANSACTION_MOVE_OTHER_BANK_ACCOUNT",
  ),
  http=OperationHttpBinding(method="PATCH", path="/api/v1/companies/:companyId/transactions/:id", path_params={"id": "transaction_id"}),
  run=_update,
)


class RateOutput(ZodModel):
  transaction_id: _Uuid
  currency: ZString
  amount: ZMoney
  amount_sek: ZMoney | None
  exchange_rate: ZNumber | None
  exchange_rate_date: ZString | None
  refreshed: ZBool = Field(description="False when nothing was needed (SEK, or the rate was already there).")


async def _refresh_exchange_rate(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  outcome = await refresh_transaction_exchange_rate(_transaction_context(ctx), input_["transaction_id"], dry_run=dry_run)
  if not outcome.ok or outcome.dry_run:
    return outcome
  tx = pg_row(outcome.data["transaction"])
  return OperationOutcome(
    ok=True,
    data={
      "transaction_id": tx["id"],
      **{key: tx.get(key) for key in ("currency", "amount", "amount_sek", "exchange_rate", "exchange_rate_date")},
      "refreshed": outcome.data["refreshed"],
    },
  )


TRANSACTIONS_REFRESH_EXCHANGE_RATE = Operation(
  id="transactions.refresh-exchange-rate",
  kind="write",
  scope="transactions:write",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="Fill in the Riksbanken rate and SEK amount of an unbooked foreign-currency transaction.",
    description="For an unbooked non-SEK row with no amount_sek/exchange_rate, fetches the Riksbanken rate for the transaction date and stores amount_sek, exchange_rate and exchange_rate_date. A SEK row, or one that already has both, is answered unchanged with refreshed=false. Idempotent. Dry-runnable (the dry run does not call Riksbanken).",
    use_when="A foreign-currency row shows no SEK amount (the rate lookup failed at ingest) and it is about to be booked.",
    do_not_use_for="Booked rows (the verifikat carries the rate; correct it with storno) or overriding a rate that is already set.",
    pitfalls=[
      "A booked row returns 409 TX_EXCHANGE_RATE_BOOKED.",
      "Riksbanken unavailable returns 502 TX_EXCHANGE_RATE_UNAVAILABLE (retryable).",
    ],
    example={
      "response": {
        "data": {
          "amount": -100,
          "amount_sek": -1150.4,
          "currency": "EUR",
          "exchange_rate": 11.504,
          "exchange_rate_date": "2026-05-12",
          "refreshed": True,
          "transaction_id": "a8f1…",
        },
        "meta": _META,
      }
    },
  ),
  input=TransactionInput,
  output=RateOutput,
  error_codes=(
    "TX_CATEGORIZE_TX_NOT_FOUND",
    "TX_EXCHANGE_RATE_BOOKED",
    "TX_EXCHANGE_RATE_UNAVAILABLE",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/transactions/:id/refresh-exchange-rate", path_params={"id": "transaction_id"}),
  run=_refresh_exchange_rate,
)


class LinkInput(LinkTransactionJournalEntrySchema):
  transaction_id: _Uuid = Field(description="The bank transaction id (transaction_id from GET /transactions).")


class LinkedOutput(ZodModel):
  transaction_id: _Uuid
  journal_entry_id: _Uuid
  voucher_label: ZString = Field(description='Verifikat label, e.g. "A-12".')
  invoice_id: _Uuid | None
  invoice_status: _PaidStatus | None
  paid_amount: ZMoney | None
  remaining_amount: ZMoney | None
  sale_journal_entry_id: _Uuid = OMIT
  """The sale verifikat the link booked first (defer_invoice_booking)."""


def _link_title(input_: Fields, preview: Fields | None = None) -> str:
  shown = preview or {}
  link = f"Länka {shown.get('transaction_description') or js_str(input_['transaction_id'])[:8]} → verifikat {_text(shown.get('voucher_label'))}"
  if not input_.get("invoice_id"):
    return link
  number = shown.get("invoice_number")
  return f"{link} + faktura {number if number is not None else js_str(input_['invoice_id'])[:8]}"


def _upgrade_link(params: Fields) -> Fields:
  """Staged before the operation existed with invoice_id: null when none."""
  if "invoice_id" not in params or params["invoice_id"] is not None:
    return params
  return {key: value for key, value in params.items() if key != "invoice_id"}


def _link_preview(_input: Fields, p: Fields) -> Fields:
  """The approval card's rows; the verifikat's own text stays out (it can carry counterparty free text, and the label identifies it)."""
  status = p.get("invoice_status")
  return {
    **_picked(
      p,
      "transaction_description",
      "transaction_amount",
      "transaction_currency",
      "transaction_date",
      "voucher_label",
      "voucher_date",
      "invoice_id",
      "invoice_number",
    ),
    **({"invoice_remaining_after": p["remaining_amount"]} if "remaining_amount" in p else {}),
    "will_be_fully_paid": None if status is None else status == "paid",
    # The sale verifikat approval books first (defer_invoice_booking).
    **({"books_sale_first": True, "sale_entry": p["sale_entry"]} if p.get("sale_entry") is not None else {}),
  }


def _link_extras(input_: Fields, p: Fields) -> OperationStageExtras:
  next_: Fields
  if not input_.get("invoice_id"):
    next_ = {
      "description": "After approval the tx attaches to the existing verifikat. No new bokföring. Verify with gnubok_query_journal.",
      "tool": "gnubok_query_journal",
    }
  else:
    next_ = {
      "description": "After approval the invoice's sale verifikat is booked first (preview.sale_entry, the Bokför step), then the tx attaches to the existing verifikat and the invoice flips to paid/partially_paid. Verify with gnubok_get_ar_ledger."
      if p.get("sale_entry") is not None
      else "After approval the tx attaches to the existing verifikat and the invoice flips to paid/partially_paid. No new bokföring. Verify with gnubok_get_ar_ledger.",
      "tool": "gnubok_get_ar_ledger",
    }
  # The later of the two dates: a row in an open period linked to a verifikat in a locked one must report the locked one.
  return {"next": next_, "periodDate": max(_text(p.get("transaction_date")), _text(p.get("voucher_date")))}


async def _link(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  outcome = await link_transaction_to_journal_entry(
    ctx.session,
    ctx.user_id,
    ctx.company_id,
    {"transactionId": input_["transaction_id"], "journalEntryId": input_["journal_entry_id"], "invoiceId": input_.get("invoice_id")},
    dry_run=dry_run,
  )
  if not outcome["ok"]:
    details = outcome.get("details")
    if outcome["code"] == "LINK_TX_DB_ERROR":
      reason = (details or {}).get("reason")
      return OperationOutcome(ok=False, code="UNKNOWN_ERROR", error=RuntimeError("Database error" if reason is None else js_str(reason)))
    return OperationOutcome(ok=False, code=outcome["code"], details=details)
  r = outcome["result"]
  data = {
    "transaction_id": r["transactionId"],
    "journal_entry_id": r["journalEntryId"],
    "voucher_label": r["voucherLabel"],
    "invoice_id": r["invoiceId"],
    "invoice_status": r["invoiceStatus"],
    "paid_amount": r["paidAmount"],
    "remaining_amount": r["remainingAmount"],
    **({"sale_journal_entry_id": r["saleJournalEntryId"]} if r["saleJournalEntryId"] else {}),
  }
  if not outcome.get("dryRun"):
    return OperationOutcome(ok=True, data=data)
  subject = outcome["subject"]
  return OperationOutcome(
    ok=True,
    dry_run=True,
    preview={
      **data,
      "transaction_description": subject["transactionDescription"],
      "transaction_amount": subject["transactionAmount"],
      "transaction_currency": subject["transactionCurrency"],
      "transaction_date": subject["transactionDate"],
      "voucher_date": subject["voucherDate"],
      "invoice_number": subject["invoiceNumber"],
      # The sale verifikat the link books first (defer_invoice_booking).
      **({"books_sale_first": True, "sale_entry": subject["saleEntry"]} if subject["saleEntry"] else {}),
    },
  )


TRANSACTIONS_LINK_JOURNAL_ENTRY = Operation(
  id="transactions.link-journal-entry",
  kind="write",
  scope="transactions:write",
  risk="medium",
  reversible=False,
  docs=OperationDocs(
    summary="Link a bank transaction to a verifikat that already books it (no new bookkeeping).",
    description="Anchors the row to an existing POSTED journal entry: the row counts as booked and leaves the to-book list, and nothing new is posted. With invoice_id the customer invoice is also settled against that same verifikat (an invoice_payments row, status paid or partially_paid), same currency only. A dry run answers the result the link would produce. Idempotent. Dry-runnable.",
    use_when="The affärshändelse was already booked by hand (a manual verifikat, a payment registered before the bank row arrived) and the bank row must point at it instead of being booked twice.",
    do_not_use_for="Booking the row (POST /transactions/{id}/categorize), matching it to an invoice with a new payment verifikat (POST /transactions/{id}/match-invoice), or one row against several vouchers (reconciliation links).",
    pitfalls=[
      "A row already linked to a posted verifikat returns 409 LINK_TX_TX_ALREADY_LINKED; a pointer left by a storno does not count.",
      "The verifikat must be posted: LINK_TX_JE_NOT_POSTED otherwise.",
      "invoice_id: the invoice must be open (sent, overdue, partially_paid), not a credit note, and in the transaction currency (LINK_TX_INVOICE_CURRENCY_MISMATCH); cross-currency payments go through match-invoice.",
      "invoice_id: a row larger than what the invoice still owes returns 400 MATCH_AMOUNT_EXCEEDS_REMAINING, on a dry run too: nothing is written.",
      "invoice_id: the verifikat must settle the invoice on its own side (LINK_TX_INVOICE_SETTLEMENT_SIDE): a 151x credit for a booked invoice, including a kontantmetod invoice carried over the year end, a 19xx debit for a kontantmetod invoice never booked.",
      "Faktureringsmetoden with defer_invoice_booking (Registrera men bokför inte): when the invoice was sent without its verifikat and the linked verifikat clears 151x, the invoices :book step books the sale first (dated on the invoice date); sale_journal_entry_id names it and the dry run returns it as sale_entry. A verifikat that books the revenue itself (no 151x credit) is refused with LINK_TX_INVOICE_SETTLEMENT_SIDE before any sale is planned. When the book step refuses (PERIOD_LOCKED on the invoice date, INVOICE_BOOK_NO_FISCAL_PERIOD, INVOICE_BOOK_INVALID_STATUS for a partially paid invoice), the link is refused with that code, details.sale_first is true, and nothing is written.",
    ],
    example={
      "request": {"journal_entry_id": "4d2a…"},
      "response": {
        "data": {
          "invoice_id": None,
          "invoice_status": None,
          "journal_entry_id": "4d2a…",
          "paid_amount": None,
          "remaining_amount": None,
          "transaction_id": "a8f1…",
          "voucher_label": "A-12",
        },
        "meta": _META,
      },
    },
  ),
  input=LinkInput,
  output=LinkedOutput,
  error_codes=(
    "TX_CATEGORIZE_TX_NOT_FOUND",
    "LINK_TX_TX_ALREADY_LINKED",
    "LINK_TX_JE_NOT_FOUND",
    "LINK_TX_JE_NOT_POSTED",
    "LINK_TX_JE_NOT_BANK_MOVEMENT",
    "LINK_TX_INVOICE_NOT_FOUND",
    "LINK_TX_INVOICE_NOT_OPEN",
    "LINK_TX_INVOICE_CREDIT_NOTE",
    "LINK_TX_INVOICE_CURRENCY_MISMATCH",
    "LINK_TX_INVOICE_SETTLEMENT_SIDE",
    "LINK_TX_INVOICE_RACE",
    "MATCH_INVOICE_RECORD_PAYMENT_FAILED",
    "BANK_BOOKING_CURRENCY_MISMATCH",
    "PERIOD_LOCKED",
    "INVOICE_BOOK_NO_FISCAL_PERIOD",
    "INVOICE_BOOK_INVALID_STATUS",
    "INVOICE_BOOK_FAILED",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/transactions/:id/link-journal-entry", path_params={"id": "transaction_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_link_transaction_to_journal_entry",
    title="Link Transaction to Verifikat",
    keywords=["koppla transaktion", "verifikat"],
    description="Stage linking 1 bank tx to an already-posted verifikat (no new bokföring), for an affärshändelse the user booked by hand. Pass invoice_id to also settle a kundfaktura in the same currency.",
    stage=OperationStage(
      pending_type="link_transaction_journal_entry",
      title=_link_title,
      upgrade_params=_upgrade_link,
      preview=_link_preview,
      extras=_link_extras,
    ),
  ),
  run=_link,
)


class MatchBatchInput(MatchBatchSchema, TransactionInput):
  """withTransactionId(MatchBatchSchema): the schema's fields with the path's id, and its cross-field refinements over them."""

  @zod_refine
  def _refine(self) -> "MatchBatchInput":
    ctx = RefineCtx()
    body = self.model_dump(exclude={"transaction_id"}, exclude_unset=True, by_alias=True)
    parsed = safe_parse(MatchBatchSchema, body)
    if parsed.error is not None:
      for issue in parsed.error.issues:
        if issue.code == "custom":
          ctx.add(issue.message, issue.path)
    ctx.done()
    return self


class AllocationOutput(ZodModel):
  kind: Literal["customer_invoice", "supplier_invoice"]
  invoice_id: _Uuid = OMIT
  supplier_invoice_id: _Uuid = OMIT
  payment_id: _Uuid
  status: _PaidStatus
  paid_amount: ZMoney
  remaining_amount: ZMoney
  amount: ZMoney


class MatchBatchOutput(ZodModel):
  journal_entry_id: _Uuid
  voucher_series: ZString
  voucher_number: ZInt
  allocations: list[AllocationOutput]
  total_allocated: ZMoney
  leftover: ZMoney
  total_fees: ZMoney = OMIT
  """The fee rows together; absent without fees."""
  total_debts: ZMoney = OMIT
  """The rows from before together (supplier_debts or customer_receivables); absent without them."""
  registration_journal_entry_ids: dict[str, _Uuid] = OMIT
  """Supplier invoice id to the registration verifikat booked first (defer_invoice_booking)."""
  sale_journal_entry_ids: dict[str, _Uuid] = OMIT
  """Customer invoice id to the sale verifikat booked first (defer_invoice_booking)."""


def _match_title(input_: Fields, preview: Fields | None = None) -> str:
  shown = preview or {}
  count = len(input_.get("allocations") or [])
  # Swedish plurals: kundfaktura, kundfakturor; leverantörsfaktura, leverantörsfakturor.
  noun = "leverantörsfaktura" if shown.get("allocations_kind") == "supplier_invoice" else "kundfaktura"
  summary = f"{count} {noun if count == 1 else f'{noun[:-1]}or'}"
  return f"Fördela: {shown.get('transaction_description') or js_str(input_['transaction_id'])} → {summary}"


def _match_preview(input_: Fields, p: Fields) -> Fields:
  """GDPR Art.25: the row's text identifies it for the approver; the invoice ids stay in params (the audit trail), and the lines carry
  neutral descriptions ("Kundfaktura 1 av 3")."""
  return {
    "transaction_description": p.get("transaction_description") or input_["transaction_id"],
    **_picked(p, "transaction_amount", "transaction_currency", "transaction_date", "allocations_count", "allocations_kind", "total_allocated"),
    **{key: p[key] for key in ("total_fees", "total_debts") if p.get(key)},
    **_picked(p, "expected_entry_date", "expected_description", "expected_lines", "expected_lines_balanced", "expected_fx"),
    # The registration verifikat approval books first per supplier invoice, and the sale verifikat per customer invoice
    # (defer_invoice_booking), before the samlingsverifikation.
    **({"books_registration_first": True, "registration_entries": p["registration_entries"]} if p.get("registration_entries") is not None else {}),
    **({"books_sale_first": True, "sale_entries": p["sale_entries"]} if p.get("sale_entries") is not None else {}),
  }


def _match_extras(_input: Fields, p: Fields) -> OperationStageExtras:
  """Never silent: an honoured override names the vouchers it books over, and a check that could not run says so. So does a payment the
  bank holds for one of the supplier invoices (preview.warnings), before the approver approves."""
  notes: list[str] = []
  if p.get("already_explained_by"):
    notes.append(f"Bokförs trots att {js_str(p['already_explained_by'])} redan förklarar raden (force=true).")
  elif p.get("duplicate_check_failed"):
    notes.append(DUPLICATE_CHECK_FAILED_NOTE)
  warnings = p.get("warnings")
  for warning in warnings if isinstance(warnings, list) else []:
    message = warning.get("message_sv") if isinstance(warning, Mapping) else None
    if isinstance(message, str) and message:
      notes.append(message)
  extras: OperationStageExtras = {
    "next": {
      "description": "After approval the combined verifikat is created exactly as preview.expected_lines and each invoice is advanced. Verify with gnubok_get_ar_ledger (customer) or gnubok_get_supplier_ledger.",
      "tool": "gnubok_get_supplier_ledger" if p.get("allocations_kind") == "supplier_invoice" else "gnubok_get_ar_ledger",
    }
  }
  if "transaction_date" in p:
    extras["periodDate"] = p["transaction_date"]
  if notes:
    extras["complianceNote"] = " ".join(notes)
  return extras


def _registry_sentence(code: str) -> str:
  entry = get_error_entry(code)
  return entry.message_sv if entry else code


def _already_explained_refusal(details: Mapping[str, Any], key_scopes: Sequence[ApiKeyScope] | None) -> Exception:
  """The already-explained refusal for gnubok_match_batch_allocate, coded BATCH_TX_POSSIBLE_DUPLICATE (the code every door answers). The MCP
  error envelope carries no details, so the vouchers, the link call that resolves the row and the exact force binding are all in the
  message: that is what the agent reads. One voucher is also linkable through gnubok_link_transaction_to_journal_entry (which can settle a
  kundfaktura at the same time); several need the bank 1:N pair on gnubok_reconcile_match.

  `key_scopes` is the calling key's grant (None outside the dispatcher). Without reconciliation:write, gnubok_reconcile_match is not
  callable, so the refusal says so and points where the key can go: one voucher through gnubok_link_transaction_to_journal_entry
  (transactions:write, which this tool already needs), several through a person on the Avstämning page or a reconnected connector. Keys
  minted before the reconciliation scopes existed (#1833) never gain them."""
  transaction_id = details["transaction_id"]
  ids = [voucher["journal_entry_id"] for voucher in details["vouchers"]]
  cash_account_id = details.get("cash_account_id")
  account_key = f"bank:{'<cash_account_id>' if cash_account_id is None else cash_account_id}"
  can_reconcile = key_scopes is None or has_scope(list(key_scopes), "reconciliation:write")
  named = js_stringify(ids)
  link_one = f'gnubok_link_transaction_to_journal_entry (transaction_id="{transaction_id}", journal_entry_id="{ids[0]}", invoice_id om en kundfaktura ska markeras betald samtidigt)'
  missing_scope = "den här API-nyckeln saknar behörigheten reconciliation:write, så gnubok_reconcile_match går inte att anropa med den"
  if not can_reconcile:
    link = (
      f"{link_one}. Obs: {missing_scope}; användaren kan också koppla raden på sidan Avstämning i Fortknox, eller koppla om connectorn så att den nya nyckeln får behörigheten"
      if len(ids) == 1
      else f"användaren kopplar den på sidan Avstämning i Fortknox, eller kopplar om connectorn så att den nya nyckeln får behörigheten ({missing_scope})"
    )
  elif len(ids) == 1:
    link = f'{link_one} eller gnubok_reconcile_match (account_key "{account_key}", pairs [{{ external_ids: ["{transaction_id}"], journal_entry_ids: ["{ids[0]}"] }}])'
  else:
    link = f'gnubok_reconcile_match (account_key "{account_key}", pairs [{{ external_ids: ["{transaction_id}"], journal_entry_ids: {named}, allocations: [{{ journal_entry_id, amount }}] per verifikat, summan = radens belopp }})'
  explaining = describe_explaining_set(details)
  message = (
    (
      f"force=true avvisad: expected_journal_entry_ids är inte exakt de verifikat som förklarar raden just nu ({explaining}). "
      + f"Koppla raden till dem i stället: {link}. Om raden verkligen är en separat affärshändelse: anropa igen med force=true och expected_journal_entry_ids={named}."
    )
    if details.get("force_rejected")
    else (
      f"Transaktionen ser redan ut att vara bokförd som {explaining}: bokförda verifikat utan bankkoppling på kontot summerar exakt till beloppet. "
      + f"Bokför inte igen; koppla raden till dem: {link}. Endast om raden verkligen är en separat affärshändelse: anropa igen med force=true och expected_journal_entry_ids={named}."
    )
  )
  # The registry hint names gnubok_reconcile_match; a key that cannot call it gets one it can act on.
  remediation: StructuredErrorRemediation | None = None
  if not can_reconcile and len(ids) == 1:
    remediation = {
      "description": "This key lacks the reconciliation:write scope, so gnubok_reconcile_match is not callable. Link the row to the one voucher with gnubok_link_transaction_to_journal_entry (reach it through gnubok_stage_tool when it is not in tools/list). Do not book the row again.",
      "tool": "gnubok_link_transaction_to_journal_entry",
      "args": {"transaction_id": transaction_id, "journal_entry_id": ids[0]},
    }
  elif not can_reconcile:
    remediation = {
      "description": "This key lacks the reconciliation:write scope, and one bank row against several vouchers links only through gnubok_reconcile_match. Ask the user to link the row to the listed vouchers on the Avstämning page in Fortknox, or to reconnect the connector so its new key carries reconciliation:write. Do not book the row again."
    }
  return coded_refusal("BATCH_TX_POSSIBLE_DUPLICATE", message, remediation)


def _match_refusal(failure: Fields, _input: Fields, key_scopes: Sequence[ApiKeyScope] | None = None) -> Exception | None:
  code, details = failure["code"], failure.get("details")
  if code == "BATCH_TX_POSSIBLE_DUPLICATE" and details:
    return _already_explained_refusal(details, key_scopes)
  if code == "BATCH_FOREIGN_CURRENCY":
    return coded_refusal(
      code,
      f"{_registry_sentence(code)} Kundfaktura: gnubok_match_transaction_to_invoice. Leverantörsfaktura: be användaren matcha betalningen mot fakturan i Fortknox; inget MCP-verktyg bokför den än.",
    )
  if code == "BATCH_CASH_METHOD_UNBOOKED_INVOICE":
    unbooked = (details or {}).get("invoices") or []
    numbers = ", ".join(js_str(u["id"] if u.get("invoice_number") is None else u["invoice_number"]) for u in unbooked)
    # crm#1510: gnubok_match_transaction_to_invoice takes incoming rows and customer invoices only. PH 243: one supplier invoice per call
    # books here, as the dashboard's single match books it.
    way_out = (
      " Leverantörsfakturor: anropa gnubok_match_batch_allocate med en enda allocation per faktura, på hela transaktionens belopp och utan fees; då bokförs kostnad och moms vid betalningen."
      if any(u.get("kind") == "supplier_invoice" for u in unbooked)
      else " En faktura som ensam motsvarar beloppet: gnubok_match_transaction_to_invoice."
      + " Flera fakturor: markera varje faktura som betald (gnubok_mark_invoice_as_paid), sedan gnubok_reconcile_match för att koppla transaktionen till verifikaten."
    )
    return coded_refusal(code, f"{_registry_sentence(code)} Obokförda fakturor: {numbers}.{way_out}")
  return None


async def _match_batch(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  transaction_id = input_["transaction_id"]
  body = {key: value for key, value in input_.items() if key != "transaction_id"}
  # A payment the bank holds for one of the supplier invoices (Betala via banken) stops nothing: the row may be that payment. It may as well
  # be another debit, and a signed payment still goes out on its date, so the dry run (and with it the staged proposal) and the answer say
  # so. Read before anything is written. Here, where the operations wire the blocks together: the transactions block sits below payments.
  supplier_invoice_ids = [a["supplier_invoice_id"] for a in body["allocations"] if a["kind"] == "supplier_invoice" and a.get("supplier_invoice_id")]
  bank_payments = await check_bank_held_payments(ctx.session, ctx.company_id, supplier_invoice_ids, "bank_row") if supplier_invoice_ids else None
  if bank_payments is not None and bank_payments.failed:
    ctx.log.warning("match-batch: bank payment orders could not be read", error=str(bank_payments.error), transactionId=transaction_id)
  outcome = await match_transaction_batch(ctx.session, ctx.company_id, ctx.user_id, ctx.log, transaction_id, body, dry_run=dry_run, via="api_force")
  return with_bank_held_payment_warnings(outcome, bank_payments) if bank_payments is not None else outcome


TRANSACTIONS_MATCH_BATCH = Operation(
  id="transactions.match-batch",
  kind="write",
  scope="transactions:write",
  risk="high",
  reversible=False,
  docs=OperationDocs(
    summary="Book one bank payment against several customer invoices, or several supplier invoices, in one verifikat.",
    description="Allocates the transaction across N invoices of one kind: one samlingsverifikation (bank against 1510 or 2440, kursdifferens on 3960/7960 for foreign invoices, öresavrundning on 3740, a payment service's fees on their own cost lines) and one payment row per invoice, atomically. The allocations, less the fees for customer invoices or plus the fees for supplier invoices, must sum to the transaction amount. The dry run answers the exact lines (expected_lines) the verifikat would carry. Idempotent. Dry-runnable.",
    use_when="One incoming payment covers several customer invoices, or one outgoing transfer pays several supplier invoices.",
    do_not_use_for="One invoice (POST /transactions/{id}/match-invoice or match-supplier-invoice), mixing customer and supplier invoices, or several supplier invoices never booked under kontantmetoden.",
    pitfalls=[
      "A bank row in a foreign currency returns 400 BATCH_FOREIGN_CURRENCY: the verifikat is in kronor and this door does not read the row's SEK. Match it to one invoice at a time (match-invoice, match-supplier-invoice). A SEK row against foreign invoices works: state each allocation in kronor, within 10 % of what the invoice is booked at (BATCH_FX_DEVIATION_TOO_LARGE).",
      "The allocation amounts must sum to |amount| of the transaction: BATCH_AMOUNT_EXCEEDS_TX / BATCH_AMOUNT_BELOW_TX otherwise.",
      "fees books a payment service's fee on the row: a payout net of Stripe's or a card acquirer's fee (customer invoices: allocations - fees = |amount|) or a bank's charge added to a payment (supplier invoices: allocations + fees = |amount|). Each invoice is allocated what it owed. At most 5 rows, each a debit on an active BAS class 6 account (6570 Bankkostnader, 6040 Kontokortsavgifter) with no VAT, since a payment service is exempt (ML 10 kap. 33 §): BATCH_FEE_ACCOUNT_INVALID otherwise. The fees must be smaller than the invoices (BATCH_FEE_TOO_LARGE). A platform's commission is a taxable service, not a fee row: book it from the platform's invoice.",
      "supplier_debts books the part of a supplier payment that pays invoices registered before the company kept its books here (a SIE import carries the 2440 balance, not the invoices): a debit on an active 244x account (2440 Leverantörsskulder), no VAT, since the moms was booked with the invoice. Supplier invoices only (BATCH_DEBT_SUPPLIER_ONLY); allocations + fees + supplier_debts = |amount|. Not a fee: it may be larger than the invoices. At most 5 fee and debt rows together (BATCH_DEBT_INVALID); another account returns BATCH_DEBT_ACCOUNT_INVALID.",
      "customer_receivables is the customer side: the part of an incoming payment (a Bankgirot deposit that also pays invoices issued in the bookkeeping kept before, which a SIE import carries only as the 1510 balance) booked as a credit on an active 151x account (1510 Kundfordringar), no VAT. Customer invoices only (BATCH_RECEIVABLE_CUSTOMER_ONLY); allocations - fees + customer_receivables = |amount|. It may be larger than the invoices. At most 5 fee and receivable rows together (BATCH_RECEIVABLE_INVALID); another account returns BATCH_RECEIVABLE_ACCOUNT_INVALID. total_debts in the answer is these rows together.",
      "A row that posted vouchers already explain (each invoice marked paid by hand) returns 409 BATCH_TX_POSSIBLE_DUPLICATE with the vouchers: link the row to them instead. force=true needs expected_journal_entry_ids naming exactly that set.",
      "Kontantmetoden: unbooked SEK customer invoices paid in full book their revenue and moms here (all or none, BATCH_CASH_LINES_MIXED). One unbooked supplier invoice allocated the whole row (no fees) is booked as match-supplier-invoice books it: cost and moms at payment, its lines in the dry run. Others return 400 BATCH_CASH_METHOD_UNBOOKED_INVOICE.",
      "Faktureringsmetoden with defer_invoice_booking (Registrera men bokför inte): each supplier invoice registered without its verifikat is booked first by the supplier-invoices :book step (dated on its invoice date), then the samlingsverifikation clears its 2440; registration_journal_entry_ids names them and the dry run shows them as registration_entries. A refusal of the book step (PERIOD_LOCKED on an invoice date, SI_BOOK_NO_FISCAL_PERIOD, SI_ACCRUED_COST_PERIOD_LOCKED, SI_BOOK_INVALID_STATUS for a partially paid invoice) refuses the batch with that code and details.registration_first, before anything is booked.",
      "Faktureringsmetoden with defer_invoice_booking (Registrera men bokför inte): each customer invoice sent without its verifikat gets its sale booked first by the invoices :book step (dated on its invoice date), then the samlingsverifikation clears its 1510; sale_journal_entry_ids names them and the dry run shows them as sale_entries. A refusal of the book step (PERIOD_LOCKED on an invoice date, INVOICE_BOOK_NO_FISCAL_PERIOD, INVOICE_BOOK_INVALID_STATUS for a partially paid invoice) refuses the batch with that code and details.sale_first, before anything is booked.",
      "Proformas and quotes return 400 MATCH_INVOICE_NOT_INVOICE_TYPE.",
      "A supplier invoice with a payment the bank holds (Betala via banken) is not refused: the row may be that payment. The dry run's preview.bank_payments names each such order (payment_order_id, status, signed, requested_execution_date, amount) and preview.warnings says it, as the answer's meta.warnings does, each warning naming the order (payment_order_id) and the invoice (supplier_invoice_id): SI_SIGNED_BANK_PAYMENT when a payment that is signed or being signed still goes out on its date, so unless this row is that payment the supplier is paid twice (cancel the order first with POST /payment-orders/{id}/cancel, or match another row); SI_UNSIGNED_BANK_PAYMENT when it waits unsigned: it never executes, and the status sync asks the bank to cancel it once the invoice no longer needs paying; SI_BANK_PAYMENT_CHECK_FAILED when the orders could not be read. Both are part of the preview a Preview-Token pins: an order that moves (signed, cancelled, executed) between the dry run and a commit or staging that sends its Preview-Token answers 409 PREVIEW_STALE with the preview as it now stands.",
    ],
    example={
      "request": {
        "allocations": [{"amount": 500, "invoice_id": "2b1c…", "kind": "customer_invoice"}, {"amount": 750, "invoice_id": "3c2d…", "kind": "customer_invoice"}]
      },
      "response": {
        "data": {"allocations": [], "journal_entry_id": "4d2a…", "leftover": 0, "total_allocated": 1250, "voucher_number": 12, "voucher_series": "A"},
        "meta": _META,
      },
    },
  ),
  input=MatchBatchInput,
  output=MatchBatchOutput,
  error_codes=(
    "MATCH_INVOICE_NOT_INVOICE_TYPE",
    "BATCH_TX_POSSIBLE_DUPLICATE",
    "BATCH_TX_EXPLAINED_CHECK_FAILED",
    "BATCH_CASH_METHOD_UNBOOKED_INVOICE",
    "BATCH_CASH_LINES_INVALID",
    "BATCH_CASH_LINES_MIXED",
    "BATCH_TX_NOT_FOUND",
    "BATCH_TX_ALREADY_BOOKED",
    "BANK_ROW_IGNORED",
    "BANK_ROW_READ_FAILED",
    "BATCH_FOREIGN_CURRENCY",
    "BATCH_TX_ZERO_AMOUNT",
    "BATCH_DIRECTION_MISMATCH",
    "BATCH_INVOICE_NOT_FOUND",
    "BATCH_SUPPLIER_INVOICE_NOT_FOUND",
    "BATCH_INVOICE_NOT_OPEN",
    "BATCH_SUPPLIER_INVOICE_NOT_OPEN",
    "BATCH_AMOUNT_EXCEEDS_TX",
    "BATCH_AMOUNT_BELOW_TX",
    "BATCH_FX_DEVIATION_TOO_LARGE",
    "BATCH_FEE_INVALID",
    "BATCH_FEE_ACCOUNT_INVALID",
    "BATCH_FEE_TOO_LARGE",
    "BATCH_DEBT_INVALID",
    "BATCH_DEBT_ACCOUNT_INVALID",
    "BATCH_DEBT_SUPPLIER_ONLY",
    "BATCH_RECEIVABLE_INVALID",
    "BATCH_RECEIVABLE_ACCOUNT_INVALID",
    "BATCH_RECEIVABLE_CUSTOMER_ONLY",
    "BATCH_PERIOD_LOCKED",
    "BATCH_RPC_FAILED",
    "BATCH_NO_FISCAL_PERIOD",
    "PERIOD_LOCKED",
    "SI_BOOK_NO_FISCAL_PERIOD",
    "SI_BOOK_INVALID_STATUS",
    "SI_BOOK_FAILED",
    "INVOICE_BOOK_NO_FISCAL_PERIOD",
    "INVOICE_BOOK_INVALID_STATUS",
    "INVOICE_BOOK_FAILED",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/transactions/:id/match-batch", path_params={"id": "transaction_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_match_batch_allocate",
    title="Batch-Allocate Payment",
    visibility="default",
    keywords=["klumpbetalning", "fördela betalning", "matcha betalningar"],
    description="Stage 1 SEK bank tx vs N customer OR N supplier invoices, one verifikat. fees: customer -, supplier +. supplier_debts/customer_receivables: old 244x/151x balance (+). preview.expected_lines = what posts.",
    stage=OperationStage(
      pending_type="match_batch_allocate",
      title=_match_title,
      preview=_match_preview,
      extras=_match_extras,
      refusal=_match_refusal,
    ),
  ),
  run=_match_batch,
)


class BulkBookOutput(ZodModel):
  mode: Literal["link_existing", "create_new"]
  journal_entry_id: _Uuid
  voucher_series: ZString | None
  voucher_number: ZInt | None
  linked_tx_count: ZInt
  tx_sum: ZMoney = Field(description="Signed SEK sum of the booked rows.")
  docs_linked: ZInt


def _bulk_title(input_: Fields, preview: Fields | None = None) -> str:
  """What a reviewer approves from (often on a phone): amount, direction, date and the first row's counterparty; preview_data stays
  aggregate-only."""
  p = preview or {}
  count = len(input_["tx_ids"])
  currency = p.get("currency")
  tx_sum = p.get("tx_sum")
  amount = f"{'+' if p.get('direction') == 'income' else '-'}{format_amount(abs(0 if tx_sum is None else tx_sum))} {'SEK' if currency is None else currency}"
  lead = _text(p.get("lead_description")) + (f" (+{count - 1} till)" if count > 1 else "")
  tx_date = _text(p.get("tx_date"))
  if not input_.get("existing_journal_entry_id"):
    return f"Samlingsverifikation {amount} {tx_date}: {lead}"
  dates = f"{tx_date} t.o.m. {p['tx_date_to']}" if p.get("tx_date_to") else tx_date
  return f"Länka {count} transaktioner {amount} {dates} till verifikat: {lead}"


def _upgrade_bulk(params: Fields) -> Fields:
  """Staged before the operation existed: new_entry {description, lines} for a new verifikat and allow_duplicate for the reviewed override."""
  if "new_entry" not in params and "allow_duplicate" not in params:
    return params
  new_entry = params.get("new_entry")
  upgraded = {key: value for key, value in params.items() if key not in ("new_entry", "allow_duplicate", "existing_journal_entry_id")}
  if params.get("existing_journal_entry_id"):
    upgraded["existing_journal_entry_id"] = params["existing_journal_entry_id"]
  if new_entry is not None:
    upgraded |= {new: new_entry[old] for old, new in (("description", "entry_description"), ("lines", "manual_lines")) if old in new_entry}
  if params.get("allow_duplicate") is True:
    upgraded["force"] = True
  return upgraded


def _pin_bulk(input_: Fields, p: Fields) -> Fields:
  """What the approver saw is what posts: manual lines staged with the dimension codes the names resolved to and the account rules applied, a
  template's default bag with the resolved codes."""
  lines = p.get("lines")
  if input_.get("manual_lines") and lines is not None:
    return {
      **{key: value for key, value in input_.items() if key != "default_dimensions"},
      "manual_lines": [
        {
          **_picked(line, "account_number", "debit_amount", "credit_amount", "currency"),
          **{key: line[key] for key in ("line_description", "dimensions") if line.get(key)},
        }
        for line in lines
      ],
    }
  defaults = input_.get("default_dimensions")
  first_bag = lines[0].get("dimensions") if lines else None
  if defaults is not None and first_bag is not None:
    pinned = {key: default if first_bag.get(key) is None else first_bag[key] for key, default in defaults.items()}
    return {**input_, "default_dimensions": pinned}
  return input_


def _bulk_preview(_input: Fields, p: Fields) -> Fields:
  """The approval card's rows (BulkBookPreview): aggregates and the kontering, named; no per-row texts or counterparty ids."""
  lines = p.get("lines")
  return {
    **_picked(p, "tx_count", "tx_date"),
    **({"tx_date_to": p["tx_date_to"]} if p.get("tx_date_to") else {}),
    **_picked(p, "tx_sum", "currency", "direction", "mode"),
    **(
      {
        "entry_description": p.get("entry_description"),
        "lines": [
          {
            **_picked(line, "account_number", "debit_amount", "credit_amount"),
            "account_name": line.get("account_name"),
            "line_description": line.get("line_description"),
          }
          for line in lines
        ],
      }
      if isinstance(lines, list)
      else {}
    ),
    # will_activate_accounts: the BAS accounts the approval adds to the chart (crm#1501), as gnubok_create_voucher shows them.
    **{key: p[key] for key in ("dimension_resolutions", "will_activate_accounts") if p.get(key) is not None},
  }


def _bulk_extras(_input: Fields, p: Fields) -> OperationStageExtras:
  # The latest row date: a link may carry rows of several dates.
  tx_date = _text(p.get("tx_date") if p.get("tx_date_to") is None else p["tx_date_to"])
  return {
    "next": {
      "description": "After approval the verifikat carries the combined business event. Verify with gnubok_query_journal or gnubok_get_reconciliation_status.",
      "tool": "gnubok_query_journal",
    },
    # The later of the two dates: rows in an open period linked to a verifikat in a locked one must report the locked one.
    "periodDate": max(tx_date, _text(p.get("existing_entry_date"))),
  }


def _possible_double_booking(code: str, details: Fields) -> Exception | None:
  candidate = details.get("candidate")
  if not candidate:
    return None
  transaction_id, label, entry_date = details.get("transaction_id"), candidate["voucher_label"], candidate["entry_date"]
  covering = candidate.get("covering")
  if covering:
    # Issue #101: a samlingsverifikat already holds the row's day.
    account = candidate.get("account_number")
    return coded_refusal(
      code,
      f"Possible double booking: transaction {transaction_id} falls in the period of samlingsverifikat {label} ({entry_date}), "
      + f"which still has {js_str(covering['unlinked'])} SEK on {'the account' if account is None else account} that no transaction is linked to. "
      + "Link the transaction to that verifikat (gnubok_reconcile_match; existing_journal_entry_id links several at once only when they sum to its net on the account) or ignore it (gnubok_ignore_transaction). "
      + "Call again with force=true only after the user confirms it is not part of that verifikat.",
    )
  unverified = "" if candidate.get("amount_verified") else ", though the amounts could not be compared in SEK"
  return coded_refusal(
    code,
    f"Possible double booking: transaction {transaction_id} looks already booked by verifikat {label} ({entry_date}){unverified}. "
    + "Link the transaction to that verifikat instead. Call again with force=true only after the user confirms it is a genuinely separate business event.",
  )


def _amount_mismatch(code: str, d: Fields) -> Exception | None:
  """The staging dry run asks the RPC's bank net (crm#1501): name the account and both amounts, or for a transfer between own cash accounts
  the doors that book it."""
  if d.get("bank_accounts") is None:
    return None
  own = ", ".join(d["bank_accounts"])
  if d.get("transfer_accounts") is not None:
    other = ", ".join(d["transfer_accounts"])
    way_out = (
      "Link each row to the verifikat with gnubok_link_transaction_to_journal_entry."
      if d.get("link_existing")
      else f'Book the row with gnubok_categorize_transaction (account_override "{d["transfer_accounts"][0]}"), then link the row on {other} to that verifikat with gnubok_link_transaction_to_journal_entry.'
    )
    return coded_refusal(
      code,
      f"A transfer between the company's own cash accounts ({own} and {other}) cannot be bulk-booked or bulk-linked: the bank net counts every 1900-1999 line, so the other end cancels the row. {way_out}",
    )
  account = own if d.get("account") is None else d["account"]
  moved_by = d.get("tx_sum") if d.get("account_tx_sum") is None else d["account_tx_sum"]
  lines_move = d.get("lines_bank_net") if d.get("account_net") is None else d["account_net"]
  return coded_refusal(
    code, f"The lines must move the rows' own bank account {account} by {js_str(moved_by)} (debit in, credit out); they move it by {js_str(lines_move)}."
  )


def _day_covered(code: str, d: Fields) -> Exception | None:
  """Which rows, through which day and what holds it (crm#1901): the registry sentence named none of them, so an agent probed day by day for
  the boundary. One verifikat is all or nothing, so the answer names the rows a retry may carry instead of booking them."""
  coverage = d.get("coverage")
  if not coverage:
    return None
  rest = d.get("uncovered_transaction_ids") or []
  refused = " ".join(f"{covered_day_reason(c)['en']} Refused for that reason: {', '.join(c['transaction_ids'])}." for c in coverage)
  return coded_refusal(
    code,
    f"Nothing was staged. {refused} A new samlingsverifikat over those rows would book the same money twice, and force does not lift this refusal: "
    + "link them to the verifikat that holds them (existing_journal_entry_id; they must sum to its net on the account) or ignore them (gnubok_ignore_transaction). "
    + (f"Not affected: {', '.join(rest)}. Stage those in a call of their own." if rest else "No row in the call is unaffected.")
    + " If the user says no verifikat holds the refused rows, tell them the day and what sets it: this tool cannot tell and has no override.",
  )


def _bulk_refusal(failure: Fields, _input: Fields, _key_scopes: Sequence[ApiKeyScope] | None = None) -> Exception | None:
  """The legal limits read as legal limits, with the split that works: a reader who takes them for technical ones proposes a monthly
  samlingsverifikat next."""
  code = failure["code"]
  details: Fields = failure.get("details") or {}
  match code:
    case "BULK_BOOK_TXS_NOT_FOUND":
      # The ids, not "one or more": 13 sessions in 30 days got only that.
      missing = details.get("missing_tx_ids")
      if missing is None:
        return None
      return coded_refusal(
        code,
        f"Not among this company's bank transactions: {', '.join(missing)}. Drop or correct those tx_ids (gnubok_list_uncategorized_transactions lists the unbooked ones), then stage again."
        if missing
        else "tx_ids names the same transaction more than once: send each id once.",
      )
    case "BULK_BOOK_DATE_MISMATCH":
      return coded_refusal(
        code,
        "All transactions must share the same date: BFL 5 kap 6 § tredje stycket allows a gemensam verifikation only for likartade affärshändelser on the same day, "
        + "so a monthly samlingsverifikat is not a legal option. Group the tx_ids by date and call gnubok_bulk_book_transactions once per date. "
        + "Rows that one document covers (a samlingsfaktura such as Stripe's monthly fee invoice) may be of several dates: book the document as its own verifikat and link them with existing_journal_entry_id.",
      )
    case "BULK_BOOK_DIRECTION_MISMATCH":
      return coded_refusal(
        code,
        "All transactions must share the same direction (all income or all expense): BFL 5 kap 6 § tredje stycket allows a gemensam verifikation only for likartade affärshändelser, "
        + "and an inflow and an outflow are not alike. Call gnubok_bulk_book_transactions once for the income rows and once for the expense rows.",
      )
    case "BULK_BOOK_MIXED_CURRENCY":
      return coded_refusal(
        code,
        "All transactions must share the same currency. Book a foreign-currency row on its own; a SEK row against foreign invoices goes through gnubok_match_batch_allocate (which handles the FX diff on 7960/3960).",
      )
    case "TRANSACTION_BOOK_POSSIBLE_DUPLICATE":
      return _possible_double_booking(code, details)
    case "BULK_BOOK_AMOUNT_MISMATCH":
      return _amount_mismatch(code, details)
    case "BULK_BOOK_INVALID_ACCOUNT":
      inactive, unknown = details.get("inactive_accounts"), details.get("not_in_chart")
      if inactive is None and unknown is None:
        return None
      return coded_refusal(
        code,
        f"Not active in the chart: {', '.join([*(inactive or []), *(unknown or [])])}. Ask the user, then activate them with gnubok_activate_accounts (BAS 2026 numbers; it also reactivates a deactivated one) and stage again.",
      )
    case "BULK_BOOK_LEDGER_DAY_COVERED":
      return _day_covered(code, details)
  return None


async def _bulk_book(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return await bulk_book_transactions(ctx.session, ctx.company_id, ctx.user_id, ctx.log, input_, dry_run=dry_run, via="api_force")


TRANSACTIONS_BULK_BOOK = Operation(
  id="transactions.bulk-book",
  kind="write",
  scope="transactions:write",
  risk="high",
  reversible=False,
  docs=OperationDocs(
    summary="Book several SEK bank transactions as one samlingsverifikat, or link them to one posted verifikat.",
    description="Puts up to 200 transactions on ONE verifikat (samlingsverifikation, BFL 5 kap 6 §), in exactly one of three ways: existing_journal_entry_id links them to an already-posted voucher whose bank net equals their sum (nothing new is posted; the rows may be of several dates, e.g. a month of Stripe fee rows settled by the verifikat of Stripe's monthly fee invoice); template_id + mode + entry_description expands a booking template per row (one_line_per_tx) or on the sum (sum_per_account); manual_lines + entry_description posts caller-built balanced lines. A new verifikat needs rows of one date. SEK only. The dry run answers the lines and the signed sum (tx_sum). Idempotent. Dry-runnable.",
    use_when="Many small same-day rows of one kind (Swish sales, card fees, a daily settlement) should be one verifikat, or one posted verifikat settles rows of several days (a samlingsfaktura of at most a month, such as Stripe's monthly fee invoice).",
    do_not_use_for="A new verifikat over rows of several dates (a monthly samlingsverifikat is not legal: one per date), foreign-currency rows (book them one by one), or one row against invoices (POST /transactions/{id}/match-batch).",
    pitfalls=[
      "All rows must share one direction and currency SEK, and one date unless they are linked to an existing verifikat: BULK_BOOK_DATE_MISMATCH / BULK_BOOK_DIRECTION_MISMATCH / BULK_BOOK_MIXED_CURRENCY / BULK_BOOK_FOREIGN_CURRENCY otherwise.",
      "A row that looks already booked returns 409 TRANSACTION_BOOK_POSSIBLE_DUPLICATE naming it; resend with force=true only after reviewing the candidate (each dismissal is logged in behandlingshistorik).",
      "manual_lines accounts must be active in the company's chart (BULK_BOOK_INVALID_ACCOUNT) and balance; amounts are kronor, account numbers strings.",
      "The lines on 1900-1999 must net to the rows' sum (BULK_BOOK_AMOUNT_MISMATCH), so a transfer between two own cash accounts is refused: categorize the row with account_override set to the other cash account, then link the other row with POST /transactions/{id}/link-journal-entry.",
      "default_dimensions tag the business lines only: the bank side and the moms lines stay untagged. A line's own dimensions are kept as given.",
      "A posted samlingsverifikat is permanent: undo with storno (POST /journal-entries/{id}/reverse).",
    ],
    example={
      "request": {"entry_description": "Swish-försäljning 2026-05-12", "mode": "sum_per_account", "template_id": "5e4f…", "tx_ids": ["a8f1…", "b9e2…"]},
      "response": {
        "data": {
          "docs_linked": 0,
          "journal_entry_id": "4d2a…",
          "linked_tx_count": 2,
          "mode": "create_new",
          "tx_sum": 1250,
          "voucher_number": 57,
          "voucher_series": "A",
        },
        "meta": _META,
      },
    },
  ),
  input=BulkBookSchema,
  output=BulkBookOutput,
  error_codes=(
    "BULK_BOOK_TXS_NOT_FOUND",
    "BULK_BOOK_MIXED_CURRENCY",
    "BULK_BOOK_FOREIGN_CURRENCY",
    "TRANSACTION_BOOK_POSSIBLE_DUPLICATE",
    "BULK_BOOK_INVALID_ACCOUNT",
    "BULK_BOOK_TEMPLATE_NOT_FOUND",
    "IMPORT_VAT_WITHOUT_BASE",
    "BULK_BOOK_TX_ALREADY_BOOKED",
    "BANK_ROW_IGNORED",
    "BANK_ROW_READ_FAILED",
    "BULK_BOOK_TX_ZERO_AMOUNT",
    "BULK_BOOK_DATE_MISMATCH",
    "BULK_BOOK_DIRECTION_MISMATCH",
    "BULK_BOOK_VOUCHER_NOT_FOUND",
    "BULK_BOOK_VOUCHER_NOT_POSTED",
    "LINK_TX_JE_NOT_BANK_MOVEMENT",
    "BULK_BOOK_AMOUNT_MISMATCH",
    "VOUCHER_BANK_LEG_CONSUMED",
    "BULK_BOOK_UNBALANCED",
    "BULK_BOOK_PERIOD_LOCKED",
    "BULK_BOOK_RPC_FAILED",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/transactions/bulk-book"),
  mcp=OperationMcpBinding(
    name="gnubok_bulk_book_transactions",
    title="Bulk-Book Transactions",
    visibility="default",
    keywords=["bokför", "kontera", "massbokföring", "banktransaktioner"],
    description="Stage N SEK bank txs of one direction: 1 samlingsverifikat of one date (BFL 5 kap 6§) via template or manual_lines, or a link (any dates) to a posted verifikat. Dimensions: code or name.",
    stage=OperationStage(
      pending_type="bulk_book_transactions",
      title=_bulk_title,
      upgrade_params=_upgrade_bulk,
      pin_params=_pin_bulk,
      preview=_bulk_preview,
      extras=_bulk_extras,
      refusal=_bulk_refusal,
    ),
  ),
  run=_bulk_book,
)


TRANSACTION_OPERATIONS: tuple[Operation, ...] = (
  TRANSACTIONS_DELETE,
  TRANSACTIONS_UPDATE,
  TRANSACTIONS_REFRESH_EXCHANGE_RATE,
  TRANSACTIONS_LINK_JOURNAL_ENTRY,
  TRANSACTIONS_MATCH_BATCH,
  TRANSACTIONS_BULK_BOOK,
)
