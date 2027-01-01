# ruff: noqa: E501 (the operations' prose, verbatim)
"""Invoice-inbox (Underlag) operations (port of src/lib/operations/inbox-items.ts): list and read inbox items, correct a reading's fields,
release a transaction match, discard an item, put a discarded one back, and turn one into a registered supplier invoice. The rules live in
api.documents.inbox_item_actions, api.operations.inbox_restore and the conversion, shared with the dashboard's routes.

The conversion is api.documents.inbox_convert, still Accounted's previous one: agent.api.20 ports its successor
(src/lib/operations/inbox-convert.ts) and points every caller at it.

Stamping an item against a verifikat stays the hand-written v1 route (POST /inbox-items/{id}/stamp).

MCP: list, get, the reading and the conversion have hand-written tools (gnubok_list_inbox_items, gnubok_get_inbox_item,
gnubok_set_inbox_extracted_data, gnubok_create_supplier_invoice_from_inbox), so those operations are v1 only. Delete and unmatch get
generated staged tools. The deleted-items list and the restore are v1 only for now."""

from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import ConfigDict, Field

from api.agent import service as agent
from api.common.api_schemas._shared import AccountNumber, ExchangeRate, ExpenseAccrualAccount, IsoDate, Uuid, VatRateDecimal
from api.common.api_schemas.enums import CurrencySchema, VatTreatmentSchema
from api.common.api_schemas.invoices import OptionalIsoDateOrEmpty, SupplierVatBreakdownSchema
from api.common.api_schemas.purchasing import CreateSupplierInvoiceSchema, SupplierInvoiceNumber
from api.common.js_error import js_slice
from api.common.shared_types import SupplierInvoiceReverseChargeKind
from api.common.zod import (
  OMIT,
  RefineCtx,
  ZBool,
  ZCoerceInt,
  ZInt,
  ZMoney,
  ZNumber,
  ZodModel,
  ZString,
  ZTrue,
  gte,
  js_trim,
  lte,
  min_len,
  refine,
  safe_parse,
  uuid,
  zod_refine,
)
from api.dimensions.service import DimensionsBagSchema
from api.documents.inbox_bank_match import BankMatchSchema
from api.documents.inbox_convert import convert_inbox_item_to_supplier_invoice
from api.documents.inbox_item_actions import (
  UnderlagStatus,
  UpdateInboxItemFieldsSchema,
  delete_inbox_item,
  get_inbox_item,
  list_inbox_items_page,
  unmatch_inbox_item_transaction,
  update_inbox_item_fields,
)
from api.documents.intake_sources import IntakeSourceId
from api.documents.reading.load import load_document_reading
from api.documents.reading.schema import DocumentReadingSchema
from api.invoices.peppol_reading import peppol_reader
from api.money import to_double
from api.operations.documents import documents_context, documents_outcome
from api.operations.inbox_restore import REMOVED_INBOX_ITEMS_LIMIT, list_removed_inbox_items, restore_inbox_item
from api.operations.types import (
  Fields,
  NoInput,
  Operation,
  OperationContext,
  OperationDocs,
  OperationHttpBinding,
  OperationMcpBinding,
  OperationOutcome,
  OperationStage,
  fixed_title,
)
from api.supplier_invoices.inbox_purchase_category import InboxPurchaseCategorySchema

type _Uuid = Annotated[ZString, uuid()]

_META = {"request_id": "req_…", "api_version": "2026-05-12"}


# ── Inputs ───────────────────────────────────────────────────────────────────────────────────────────────────


class ListInboxItemsInput(ZodModel):
  status: Literal["received", "error"] = Field(default=OMIT, description="error = extraction failed.")
  unprocessed_only: Literal["true", "false"] = Field(
    default=OMIT, description="true = only open items: no link, not in Arkiv, and no verifikat holds the document."
  )
  cursor: ZString = Field(default=OMIT, description="next_cursor from the previous page. Omit for the first page.")
  limit: Annotated[ZCoerceInt, gte(1), lte(100)] = Field(default=OMIT, description="Page size, 1-100 (default 50).")


class InboxItemInput(ZodModel):
  inbox_item_id: _Uuid = Field(description="The inbox item id (inbox_item_id from the list).")


class GetInboxItemInput(InboxItemInput):
  include: Literal["reading"] = Field(
    default=OMIT, description="reading = add the one reading of the document: every field with its source and evidence level."
  )


class UpdateExtractedDataInput(UpdateInboxItemFieldsSchema):
  inbox_item_id: _Uuid = Field(description="The inbox item id (inbox_item_id from the list).")

  @zod_refine
  def _corrects_something(self) -> None:
    ctx = RefineCtx()
    if not self.model_fields_set & {"documentKind", "supplier", "invoice", "totals"}:
      ctx.add("Send at least one of documentKind, supplier, invoice or totals.")
    ctx.done()


class ConvertInboxItemLineInput(ZodModel):
  """A line of the conversion: CreateSupplierInvoiceItemSchema's fields without its cross-field rules, which the conversion runs on the
  whole invoice."""

  model_config = ConfigDict(extra="forbid")

  description: Annotated[ZString, min_len(1, "Item description is required")]
  amount: ZMoney = Field(default=OMIT, description="Line amount excluding VAT. Or quantity x unit_price.")
  quantity: ZNumber = OMIT
  unit: ZString = OMIT
  unit_price: ZMoney = OMIT
  account_number: AccountNumber = Field(description='BAS cost account as a STRING, e.g. "6110".')
  vat_rate: VatRateDecimal = Field(default=OMIT, description="0, 0.06, 0.12 or 0.25. Omitted follows vat_treatment.")
  vat_amount: ZMoney = Field(
    default=OMIT, description="This line's own VAT, booked as given (partial deduction). Omitted: the line's share of the VAT per rate."
  )
  vat_code: ZString = OMIT
  reverse_charge_rate: Annotated[ZNumber, refine(lambda r: r in (0.06, 0.12, 0.25), "reverse_charge_rate must be 0.06, 0.12, or 0.25")] = OMIT
  apply_slp: ZBool = OMIT
  accrual_period_start: IsoDate | None = None
  accrual_period_end: IsoDate | None = None
  accrual_balance_account: ExpenseAccrualAccount | None = None
  dimensions: DimensionsBagSchema = Field(
    default=OMIT, description='This line\'s tags {"<sie_dim_no>":"<code>"}, e.g. {"6":"P001"}; wins per key over default_dimensions.'
  )


class ConvertInboxItemInput(ZodModel):
  """Exactly the fields the conversion honours. The dashboard's form posts the full supplier-invoice schema, but this path does not read
  öresavrundning or the private-payment fields: they are refused with 400 instead of accepted and silently dropped."""

  model_config = ConfigDict(extra="forbid")

  inbox_item_id: _Uuid = Field(description="The inbox item id (inbox_item_id from the list).")
  supplier_id: Uuid = Field(description="The supplier (supplier_id from GET /suppliers).")
  # Required here: an underlag carries the supplier's own number (only a självfaktura, which is never converted, takes one from our series).
  supplier_invoice_number: SupplierInvoiceNumber
  invoice_date: IsoDate
  due_date: IsoDate = OMIT
  delivery_date: OptionalIsoDateOrEmpty = OMIT
  currency: CurrencySchema = OMIT
  exchange_rate: ExchangeRate = OMIT
  vat_treatment: VatTreatmentSchema = OMIT
  reverse_charge: ZBool = OMIT
  reverse_charge_kind: SupplierInvoiceReverseChargeKind = OMIT
  payment_reference: ZString = OMIT
  notes: ZString = OMIT
  default_dimensions: DimensionsBagSchema = Field(
    default=OMIT,
    description='Tags for every line {"<sie_dim_no>":"<code>"}, e.g. {"1":"KS01","6":"P001"}: kostnadsställe 1, projekt 6, codes from GET /dimensions.',
  )
  vat_breakdown: SupplierVatBreakdownSchema = Field(
    default=OMIT,
    description='The VAT per rate the document states, e.g. [{"vat_rate":0.25,"vat_amount":3864.11}]. Omitted: the VAT on the summed base per rate.',
  )
  items: Annotated[list[ConvertInboxItemLineInput], min_len(1, "At least one item is required")]


# ── Answers ──────────────────────────────────────────────────────────────────────────────────────────────────


class InboxItemSummaryOutput(ZodModel):
  inbox_item_id: _Uuid
  status: ZString = Field(description="received or error (extraction failed).")
  source: ZString = Field(description="How it arrived: email, upload, api, whatsapp, ...")
  created_at: ZString
  document_id: _Uuid | None
  kind_hint: ZString | None = Field(description="Declared kind: a +lev / +ver address tag, the type Arkiv queued it as, or a person's type in Dokument.")
  vendor_name: ZString | None = Field(description="Supplier name as read from the document.")
  amount: ZNumber | None = Field(description="Total as read from the document, in its currency.")
  currency: ZString | None
  invoice_date: ZString | None
  processed: ZBool = Field(
    description="True once the item is not open: a transaction match, a supplier invoice or a verifikat, Arkiv took it, or a verifikat holds its document."
  )
  matched_supplier_id: _Uuid | None
  matched_transaction_id: _Uuid | None
  matched_transaction_journal_entry_id: _Uuid | None = Field(description="The verifikat that booked the matched transaction, when it is booked.")
  created_supplier_invoice_id: _Uuid | None
  created_journal_entry_id: _Uuid | None
  underlag_status: UnderlagStatus | None = Field(
    description="For a matched item whose transaction is booked: whether THIS item's document reached that verifikat (anchored) or not. Null otherwise."
  )
  email_from: ZString | None
  email_subject: ZString | None
  email_received_at: ZString | None
  error_message: ZString | None


class InboxItemsOutput(ZodModel):
  inbox_items: list[InboxItemSummaryOutput]
  next_cursor: ZString | None


class InboxItemOutput(InboxItemSummaryOutput):
  extracted_data: dict[ZString, Any] | None
  purchase_category: InboxPurchaseCategorySchema | None = Field(
    description="What the underlag bought, computed when read; null when the evidence is ambiguous. Not a booking: the account stays the booking's."
  )
  extraction_skipped: ZBool
  email_body_text: ZString | None
  file_name: ZString | None
  updated_at: ZString
  intake_source: IntakeSourceId | None = Field(
    description="The door it came through, one id across every channel: intake_email, mailbox, whatsapp, upload, peppol, partner_api, mcp, migration, system, ... `source` keeps the legacy value (upload covers several doors)."
  )
  reading: DocumentReadingSchema = Field(default=OMIT, description="Only with include=reading.")
  bank_match: BankMatchSchema | None = Field(
    description="Match on arrival: the bank transaction the item looks already paid by, or null. evidence_level is exakt (OCR and amount), stark (amount and the payee's giro) or trolig (amount, date and name), never a score."
  )


class DeletedInboxItemOutput(ZodModel):
  inbox_item_id: _Uuid
  deleted: ZTrue


class RemovedByOutput(ZodModel):
  actor_type: ZString = Field(description="The door that deleted it: user, api_key, mcp_oauth, agent_chat, ...")
  user_id: _Uuid | None = Field(description="The person who deleted it, or whom the key or agent acted for.")


class RemovedInboxItemOutput(ZodModel):
  inbox_item_id: _Uuid = Field(description="The item's own id, the one to put back.")
  document_id: _Uuid = Field(description="The document it carried, still in the archive.")
  file_name: ZString | None
  vendor_name: ZString | None = Field(description="Supplier name as read from the document.")
  amount: ZNumber | None = Field(description="Total as read from the document, in its currency.")
  currency: ZString | None
  email_from: ZString | None
  email_subject: ZString | None
  removed_at: ZString = Field(description="When it was deleted.")
  removed_by: RemovedByOutput = Field(description="Who deleted it.")


class RemovedInboxItemsOutput(ZodModel):
  removed_items: list[RemovedInboxItemOutput]


class RestoredInboxItemOutput(ZodModel):
  inbox_item_id: _Uuid
  document_id: _Uuid
  restored: ZTrue


class UnmatchedInboxItemOutput(ZodModel):
  inbox_item_id: _Uuid
  matched_transaction_id: None
  released_transaction_id: _Uuid | None


class CorrectedInboxItemOutput(ZodModel):
  inbox_item_id: _Uuid
  extracted_data: dict[ZString, Any]


class ConvertedInboxItemOutput(ZodModel):
  supplier_invoice_id: _Uuid
  arrival_number: ZInt | None = Field(description="Ankomstnummer.")
  status: ZString
  currency: ZString
  total: ZNumber
  total_sek: ZNumber | None
  registration_journal_entry_id: _Uuid | None = Field(description="The registration verifikat, or null when the company defers booking.")
  inbox_item_id: _Uuid


# ── Runs ─────────────────────────────────────────────────────────────────────────────────────────────────────


async def _list(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return documents_outcome(await list_inbox_items_page(documents_context(ctx), input_))  # type: ignore[arg-type]


async def _read(session: Any, company_id: Any, target: Any) -> Any:
  return await load_document_reading(session, company_id, target, peppol_reader)


async def _get(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  reading = _read if input_.get("include") == "reading" else None
  return documents_outcome(await get_inbox_item(documents_context(ctx), input_["inbox_item_id"], reading=reading))


async def _delete(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  outcome = documents_outcome(await delete_inbox_item(documents_context(ctx), input_["inbox_item_id"], dry_run=dry_run))
  if not outcome.ok or outcome.dry_run:
    return outcome
  return OperationOutcome(ok=True, data={"inbox_item_id": outcome.data["id"], "deleted": True})


async def _list_removed(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return documents_outcome(await list_removed_inbox_items(documents_context(ctx)))


async def _restore(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  outcome = documents_outcome(await restore_inbox_item(documents_context(ctx), input_["inbox_item_id"], dry_run=dry_run))
  if not outcome.ok or outcome.dry_run:
    return outcome
  return OperationOutcome(ok=True, data={"inbox_item_id": outcome.data["id"], "document_id": outcome.data["document_id"], "restored": True})


async def propose_bank_match(ctx: OperationContext, inbox_item_id: str) -> None:
  """Match on arrival's look in the bank, after a write that can pair the item with another row, or with none."""
  await agent.propose_bank_match_for_inbox_item(ctx.session, ctx.company_id, inbox_item_id, documents_context(ctx).log)


async def _unmatch(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  outcome = documents_outcome(await unmatch_inbox_item_transaction(documents_context(ctx), input_["inbox_item_id"], dry_run=dry_run))
  if not outcome.ok or outcome.dry_run:
    return outcome
  await propose_bank_match(ctx, input_["inbox_item_id"])
  released = {"matched_transaction_id": None, "released_transaction_id": outcome.data["released_transaction_id"]}
  return OperationOutcome(ok=True, data={"inbox_item_id": outcome.data["id"], **released})


async def _update_extracted_data(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  fields = {key: value for key, value in input_.items() if key != "inbox_item_id"}
  outcome = documents_outcome(await update_inbox_item_fields(documents_context(ctx), input_["inbox_item_id"], fields, dry_run=dry_run))
  if not outcome.ok or outcome.dry_run:
    return outcome
  await propose_bank_match(ctx, input_["inbox_item_id"])
  return OperationOutcome(ok=True, data={"inbox_item_id": outcome.data["id"], "extracted_data": outcome.data["extracted_data"]})


async def _convert(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  # The cross-field rules (treatment vs VAT rate, periodisering dates) are the supplier-invoice schema's: run them exactly as the
  # dashboard does.
  body = {key: value for key, value in input_.items() if key != "inbox_item_id"}
  full = safe_parse(CreateSupplierInvoiceSchema, _as_sent(body))
  if full.error is not None:
    issues = [{"field": ".".join(str(part) for part in issue.path), "message": issue.message} for issue in full.error.issues]
    return OperationOutcome(ok=False, code="VALIDATION_ERROR", details={"issues": issues})
  outcome = await convert_inbox_item_to_supplier_invoice(documents_context(ctx), input_["inbox_item_id"], full.data, dry_run=dry_run)
  if not outcome.ok or outcome.dry_run or outcome.data is None:
    return documents_outcome(
      {"ok": outcome.ok, "dryRun": outcome.dry_run, "preview": outcome.preview, "code": outcome.code, "details": outcome.details, "error": outcome.error}
    )
  invoice = outcome.data["invoice"]
  return OperationOutcome(
    ok=True,
    created=True,
    data={
      "supplier_invoice_id": invoice["id"],
      "arrival_number": invoice.get("arrival_number"),
      "status": invoice["status"],
      "currency": invoice["currency"],
      "total": invoice["total"],
      "total_sek": invoice.get("total_sek"),
      "registration_journal_entry_id": outcome.data["registration_journal_entry_id"],
      "inbox_item_id": outcome.data["inbox_item_id"],
    },
  )


def _as_sent(value: Any) -> Any:
  """The parsed amounts as the numbers a request carries, for the second parse."""
  if isinstance(value, dict):
    return {key: _as_sent(item) for key, item in value.items()}
  if isinstance(value, list):
    return [_as_sent(item) for item in value]
  return to_double(value) if isinstance(value, Decimal) else value


# ── What a staged call says ──────────────────────────────────────────────────────────────────────────────────


def _named(value: Any) -> str | None:
  return js_trim(value) or None if isinstance(value, str) else None


def delete_inbox_item_title(preview: Fields) -> str:
  """The staged delete's title from its preview: the supplier, and the file name (or the e-mail subject when there is no file). Without
  them every staged delete read the same in Granskning and the owner approved blind."""
  supplier, document = _named(preview.get("supplier_name")), _named(preview.get("file_name")) or _named(preview.get("email_subject"))
  what = ", ".join(part for part in (supplier, document) if part)
  return js_slice(f"Ta bort post ur inkorgen: {what}" if what else "Ta bort post ur inkorgen", 200)


# ── Operations ───────────────────────────────────────────────────────────────────────────────────────────────

_EXAMPLE_ITEM: Fields = {
  "amount": 499,
  "created_at": "2026-09-02T07:41:10Z",
  "created_journal_entry_id": None,
  "created_supplier_invoice_id": None,
  "currency": "SEK",
  "document_id": "4f1c…",
  "email_from": "kvitto@clasohlson.se",
  "email_received_at": "2026-09-02T07:41:02Z",
  "email_subject": "Ditt kvitto",
  "error_message": None,
  "inbox_item_id": "1b2c…",
  "invoice_date": "2026-09-01",
  "kind_hint": None,
  "matched_supplier_id": None,
  "matched_transaction_id": None,
  "matched_transaction_journal_entry_id": None,
  "processed": False,
  "source": "email",
  "status": "received",
  "underlag_status": None,
  "vendor_name": "Clas Ohlson AB",
}

INBOX_ITEMS_LIST = Operation(
  id="inbox-items.list",
  kind="read",
  scope="documents:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="List invoice-inbox items (Underlag) with a summary of what was read from each.",
    description="Returns inbox items newest first: how each arrived, the document, the vendor, total, currency and date read from it, and its links (transaction match, supplier invoice, verifikat). processed is true once the item is not open: any link, Arkiv took it, or a verifikat holds its document; unprocessed_only=true returns only the open items, so a page can run short with a next_cursor. Cursor pagination: pass next_cursor back as cursor; null on the last page. The full reading and the e-mail text are on GET /inbox-items/{id}.",
    use_when="You work the inbox: receipts and invoices waiting to be matched, converted or booked.",
    do_not_use_for="The document archive as a whole (GET /documents) or supplier invoices already registered (GET /supplier-invoices).",
    pitfalls=(
      "amount is in the document's currency: compare with a transaction's amount only after converting.",
      "A matched item whose transaction is booked can still have underlag_status unlinked: the document did not reach the verifikat.",
      "The page is in data.inbox_items with data.next_cursor; a cursor that no longer decodes starts from the first page.",
    ),
    example={"response": {"data": {"inbox_items": [_EXAMPLE_ITEM], "next_cursor": None}, "meta": _META}},
  ),
  input=ListInboxItemsInput,
  output=InboxItemsOutput,
  http=OperationHttpBinding(method="GET", path="/api/v1/companies/:companyId/inbox-items"),
  run=_list,
)

INBOX_ITEMS_GET = Operation(
  id="inbox-items.get",
  kind="read",
  scope="documents:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="Read one inbox item with its full reading and e-mail text.",
    description="Returns the item's summary plus the complete extracted_data (supplier, invoice, totals, line items, VAT breakdown), the e-mail body text and the document's file name. When the item has no reading of its own, the document's reading stands in. include=reading adds the one reading: each field under its EN 16931 name with its source (xml, vision, text, door, person) and evidence (exakt, stark, trolig, ditt_val). bank_match is the bank transaction the item looks already paid by (match on arrival), or null: a proposal, never a booking or a link.",
    use_when="You are about to correct the reading, convert the item to a supplier invoice or match it, and need every field.",
    do_not_use_for="Scanning the queue (GET /inbox-items) or downloading the file (GET /documents/{id}/download).",
    pitfalls=(
      "extracted_data is what was read, not what was booked: check it against the document before converting.",
      "extracted_data.sellerIsOwnCompany true (with documentKind other and an empty supplier) means the seller on the document is the company itself: its own sales invoice, not a purchase. Never convert it to a supplier invoice or book a cost from it; link it to the payment it brought in, or leave it. If the reading got it wrong and the document is a purchase, say so through PATCH /inbox-items/{id}: the seller it really names and its documentKind.",
      "email_body_text can carry personal data: do not copy it into notes or descriptions.",
      "An id from another company answers 404 INBOX_ITEM_NOT_FOUND.",
      "reading.fields holds only fields something read; evidence is never the model's own confidence, and a value a person cleared is null with source person.",
      "bank_match is only a proposal, re-checked on every read (the bank transaction still unbooked and claimed by nothing else). To accept it for a receipt, pair it (POST /inbox-items/{id}/match-transaction) and book the transaction; for a supplier invoice, convert it (POST /inbox-items/{id}/convert), then POST /transactions/{bank_match.transaction_id}/match-supplier-invoice.",
    ),
    example={
      "response": {
        "data": {
          **_EXAMPLE_ITEM,
          "bank_match": {
            "amount": -499,
            "basis": "rule_amount_date",
            "counterparty": "CLAS OHLSON",
            "currency": "SEK",
            "date": "2026-09-01",
            "evidence_level": "trolig",
            "transaction_id": "7d3a…",
          },
          "email_body_text": None,
          "extracted_data": {"invoice": {"currency": "SEK", "invoiceDate": "2026-09-01"}, "supplier": {"name": "Clas Ohlson AB"}, "totals": {"total": 499}},
          "extraction_skipped": False,
          "file_name": "kvitto.pdf",
          "intake_source": "intake_email",
          "purchase_category": {"code": "expense.office.supplies", "level": "Stark", "source": "counterparty", "version": "pc-2026-10"},
          "updated_at": "2026-09-02T07:41:30Z",
        },
        "meta": _META,
      }
    },
  ),
  input=GetInboxItemInput,
  output=InboxItemOutput,
  error_codes=("INBOX_ITEM_NOT_FOUND",),
  http=OperationHttpBinding(method="GET", path="/api/v1/companies/:companyId/inbox-items/:id", path_params={"id": "inbox_item_id"}),
  run=_get,
)

INBOX_ITEMS_DELETE = Operation(
  id="inbox-items.delete",
  kind="write",
  scope="documents:write",
  risk="medium",
  reversible=True,
  docs=OperationDocs(
    summary="Discard an inbox item that was never converted or booked.",
    description="Takes the item out of the inbox. A document it carried stays in the archive with its own deletion rule (DELETE /documents/{id}), and the item as it was (its reading and e-mail fields) is kept with that document, so it can be put back (POST /inbox-items/{id}/restore) when the dry run's preview answers can_be_put_back true. Refused once the item became a supplier invoice or was booked. Idempotent. Dry-runnable.",
    use_when="Spam, a duplicate delivery or a non-accounting e-mail landed in the inbox.",
    do_not_use_for="Deleting the document itself (DELETE /documents/{id}) or undoing a supplier invoice or verifikat.",
    pitfalls=(
      "A converted item returns 409 INBOX_ITEM_DELETE_CONVERTED; a booked one 409 INBOX_ITEM_DELETE_BOOKED.",
      "Not every removal can be undone: an item that carried no document (a mail without a readable attachment) keeps nothing, and one matched to a bank transaction, or whose document a verifikat holds, is not put back. The dry run's preview says which: can_be_put_back.",
      "Deleting the document afterwards (DELETE /documents/{id}) removes the kept item with it: then nothing can be put back.",
    ),
    example={"response": {"data": {"deleted": True, "inbox_item_id": "1b2c…"}, "meta": _META}},
  ),
  input=InboxItemInput,
  output=DeletedInboxItemOutput,
  error_codes=(
    "INBOX_ITEM_NOT_FOUND",
    "INBOX_ITEM_DELETE_CONVERTED",
    "INBOX_ITEM_DELETE_BOOKED",
  ),
  http=OperationHttpBinding(method="DELETE", path="/api/v1/companies/:companyId/inbox-items/:id", path_params={"id": "inbox_item_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_delete_inbox_item",
    title="Delete Inbox Item",
    description="Stage discarding an inbox item (spam, duplicate delivery). Its document stays in the archive. The preview's can_be_put_back says whether a person can put the item back from Senast borttagna. Refused once the item became a supplier invoice or was booked.",
    keywords=(
      "ta bort inkorgspost",
      "radera från inkorgen",
      "skräppost inkorg",
      "dubblett inkorg",
      "arkivera inkorgspost",
      "fel företag",
      "archive inbox item",
    ),
    stage=OperationStage(pending_type="delete_inbox_item", title=lambda _input, preview=None: delete_inbox_item_title(preview or {})),
  ),
  run=_delete,
)

INBOX_ITEMS_LIST_REMOVED = Operation(
  id="inbox-items.list-removed",
  kind="read",
  scope="documents:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="List the inbox items deleted most recently that can still be put back.",
    description=f"Returns at most {REMOVED_INBOX_ITEMS_LIMIT} deleted inbox items, newest deletion first, one per document: the file name, the vendor, total and currency of its reading, its e-mail sender and subject, when it was deleted and by whom. Only items that can be put back are listed: one that is in the inbox again, or whose document has since been booked or become the underlag of a supplier invoice, an expense claim or a bank transaction, is left out.",
    use_when="An inbox item was deleted by mistake and you need its id to put it back.",
    do_not_use_for="The inbox itself (GET /inbox-items) or the document archive (GET /documents).",
    pitfalls=(
      "Not a history of every deletion: an item deleted before deleted items were kept, one that carried no document and one whose document was deleted from the archive are never listed.",
      "The list is read from the newest deletions only, so it can be shorter than the limit after many items were put back.",
    ),
    example={
      "response": {
        "data": {
          "removed_items": [
            {
              "amount": 499,
              "currency": "SEK",
              "document_id": "4f1c…",
              "email_from": "kvitto@clasohlson.se",
              "email_subject": "Ditt kvitto",
              "file_name": "kvitto.pdf",
              "inbox_item_id": "1b2c…",
              "removed_at": "2026-11-16T09:12:44Z",
              "removed_by": {"actor_type": "user", "user_id": "8a3e…"},
              "vendor_name": "Clas Ohlson AB",
            }
          ]
        },
        "meta": _META,
      }
    },
  ),
  input=NoInput,
  output=RemovedInboxItemsOutput,
  http=OperationHttpBinding(method="GET", path="/api/v1/companies/:companyId/inbox-items/removed"),
  run=_list_removed,
)

INBOX_ITEMS_RESTORE = Operation(
  id="inbox-items.restore",
  kind="write",
  scope="documents:write",
  risk="low",
  reversible=True,
  docs=OperationDocs(
    summary="Put a deleted inbox item back in the inbox, as it was deleted.",
    description="Re-creates the item under its own id with the reading, e-mail fields, source and arrival time it had when it was deleted: nothing is read again and no new usage is counted. It comes back open: a bank transaction it was matched to is not matched again. Works once per deletion. Refused when the item or its document is in the inbox again, when the document is on a verifikat or is the underlag of a supplier invoice, an expense claim or a bank transaction, and when a byte-identical copy is queued or booked. Dry-runnable.",
    use_when="An inbox item was deleted by mistake (DELETE /inbox-items/{id}) and should be worked after all.",
    do_not_use_for="Queueing an archive document that never was an inbox item (upload it: POST /inbox-items) or undoing a supplier invoice or verifikat.",
    pitfalls=(
      "The id is the deleted item's own inbox_item_id (GET /inbox-items/removed lists them), not the document id.",
      "A second call answers 409 INBOX_ITEM_RESTORE_IN_INBOX: read the inbox instead of retrying.",
      "404 INBOX_ITEM_RESTORE_NOT_FOUND also covers an id from another company and an item whose document was deleted from the archive.",
    ),
    example={"response": {"data": {"document_id": "4f1c…", "inbox_item_id": "1b2c…", "restored": True}, "meta": _META}},
  ),
  input=InboxItemInput,
  output=RestoredInboxItemOutput,
  error_codes=(
    "INBOX_ITEM_RESTORE_NOT_FOUND",
    "INBOX_ITEM_RESTORE_IN_INBOX",
    "INBOX_ITEM_RESTORE_BOOKED",
    "INBOX_ITEM_RESTORE_LINKED",
    "INBOX_ITEM_RESTORE_DUPLICATE",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/inbox-items/:id/restore", path_params={"id": "inbox_item_id"}),
  run=_restore,
)

INBOX_ITEMS_UNMATCH_TRANSACTION = Operation(
  id="inbox-items.unmatch-transaction",
  kind="write",
  scope="documents:write",
  risk="low",
  reversible=True,
  docs=OperationDocs(
    summary="Release an inbox item's bank transaction match.",
    description="Clears the item's matched transaction, and the transaction's document pin when it is still this item's document (a document from another source stays). Answers the released transaction. The item returns to the work queue. Idempotent. Dry-runnable.",
    use_when="The item was paired with the wrong bank transaction, or should be paired again.",
    do_not_use_for="Taking a document off a transaction directly (POST /transactions/{id}/detach-document) or undoing a booked verifikat (storno).",
    pitfalls=(
      "Once the transaction is booked with this document as underlag, the transaction pin cannot be cleared (the document is räkenskapsinformation); the item's own match is released regardless.",
      "An item with no match answers success with released_transaction_id null.",
    ),
    example={"response": {"data": {"inbox_item_id": "1b2c…", "matched_transaction_id": None, "released_transaction_id": "1f2e…"}, "meta": _META}},
  ),
  input=InboxItemInput,
  output=UnmatchedInboxItemOutput,
  error_codes=("INBOX_ITEM_NOT_FOUND",),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/inbox-items/:id/unmatch-transaction", path_params={"id": "inbox_item_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_unmatch_inbox_item_transaction",
    title="Unmatch Inbox Item Transaction",
    description="Stage releasing an inbox item's bank transaction match (a wrong pairing). Also clears the transaction's document pin while it is still this item's document. The item returns to the work queue.",
    keywords=(
      "avbryt matchning",
      "fel transaktion",
      "koppla bort transaktion",
      "inkorg matchning",
    ),
    stage=OperationStage(pending_type="unmatch_inbox_item_transaction", title=fixed_title("Avbryt matchning av inkorgspost")),
  ),
  run=_unmatch,
)

INBOX_ITEMS_UPDATE_EXTRACTED_DATA = Operation(
  id="inbox-items.update-extracted-data",
  kind="write",
  scope="documents:write",
  risk="low",
  reversible=True,
  docs=OperationDocs(
    summary="Correct fields of an inbox item's reading (supplier, invoice, totals).",
    description="Merges the given fields into the item's extracted_data: documentKind (what the document is), supplier (name, orgNumber, vatNumber, address, bankgiro, plusgiro), invoice (invoiceNumber, invoiceDate, dueDate, paymentReference, currency, creditedInvoiceNumber) and totals (subtotal, vatAmount, total). Fields not named are kept, line items and the VAT breakdown included; null clears a field. A hand-set total becomes a verified total. Answers the merged reading. Idempotent. Dry-runnable.",
    use_when="The reading got a field wrong (total, date, invoice number) before the item is converted or matched.",
    do_not_use_for="Replacing the whole reading from your own extraction pipeline (MCP gnubok_set_inbox_extracted_data), or changing a registered supplier invoice.",
    pitfalls=(
      "An item already converted to a supplier invoice returns 409 INBOX_ITEM_EDIT_LOCKED.",
      "A concurrent edit returns 409 INBOX_ITEM_EDIT_CONFLICT: read the item again and retry.",
      "Dates are YYYY-MM-DD; currency is a 3-letter ISO 4217 code.",
      "A supplier_invoice whose subtotal or vatAmount is negative still counts as a credit note: correct the totals, not only documentKind.",
      "An enskild firma's orgNumber is a personnummer: only send it when it is on the document.",
    ),
    example={
      "request": {"invoice": {"invoiceDate": "2026-09-01"}, "totals": {"total": 499}},
      "response": {"data": {"extracted_data": {"invoice": {"invoiceDate": "2026-09-01"}, "totals": {"total": 499}}, "inbox_item_id": "1b2c…"}, "meta": _META},
    },
  ),
  input=UpdateExtractedDataInput,
  output=CorrectedInboxItemOutput,
  error_codes=(
    "INBOX_ITEM_NOT_FOUND",
    "INBOX_ITEM_EDIT_LOCKED",
    "INBOX_ITEM_EDIT_CONFLICT",
  ),
  http=OperationHttpBinding(method="PATCH", path="/api/v1/companies/:companyId/inbox-items/:id", path_params={"id": "inbox_item_id"}),
  run=_update_extracted_data,
)

INBOX_ITEMS_CONVERT_TO_SUPPLIER_INVOICE = Operation(
  id="inbox-items.convert-to-supplier-invoice",
  kind="write",
  scope="suppliers:write",
  risk="medium",
  reversible=False,
  docs=OperationDocs(
    summary="Register a supplier invoice from an inbox item, with its document as underlag.",
    description="Registers a supplier invoice (status registered, next ankomstnummer) from the given lines, attaches the item's document as underlag and marks the item converted. A company that books on registration gets the registration verifikat at once (cost and 2641 against 2440, with periodisering and särskild löneskatt where the lines ask); a company that defers booking gets none until the invoice is booked. A non-SEK invoice without exchange_rate gets Riksbanken's rate for invoice_date. Idempotent. Dry-runnable: the preview computes the invoice without an ankomstnummer.",
    use_when="An inbox item is a supplier invoice the company will pay later (leverantörsskuld).",
    do_not_use_for="A receipt the company already paid (book it against the bank transaction), a purchase paid privately (POST /expense-claims), a supplier credit note (credit the invoice it references: POST /supplier-invoices/{id}/credit with inbox_item_id), or registering an invoice without an inbox item (POST /supplier-invoices).",
    pitfalls=(
      "An item already converted returns 409 INBOX_ITEM_ALREADY_CONVERTED; a supplier invoice number the supplier already has returns 409 SI_CREATE_DUPLICATE_INVOICE_NUMBER with details.existing: that invoice's id, status, paid_at (null until it is paid in full), remaining_amount and voucher (the verifikat it is booked on), so you can tell whether it is paid already.",
      "Where registering posts a verifikat, an item a live verifikat books already, by its stamp or because that verifikat holds its document, returns 409 INBOX_ITEM_ALREADY_BOOKED with details.journal_entry_id: a second verifikat would book the purchase twice.",
      "A credit note (read as one, or with a negative net or VAT) returns 409 INBOX_ITEM_IS_CREDIT_NOTE with details.credit_target: the invoice it credits, or the candidates to choose from.",
      "amount is per line EXCLUDING VAT. VAT is booked per rate as the document states it: on the summed base of each rate, or the figure in vat_breakdown when it is within half an öre per line of that (else 400 VAT_BREAKDOWN_MISMATCH), spread over the lines. items[].vat_amount books a line's own VAT as given. Private-payment fields are not accepted here.",
      "Reverse charge follows POST /supplier-invoices: an EU or non-EU supplier without reverse_charge defaults to it, vat_treatment follows the flag, the payable is the net, and a line with a vat_rate other than 0 returns 400 VALIDATION_ERROR. Send reverse_charge: false for a foreign supplier that charged its own or no VAT. Goods from an EU supplier take reverse_charge_kind: \"eu_goods\" (basis 4515, ruta 20); omitted books services (4535, ruta 21).",
      "With dimensions enabled, an unknown or archived code in default_dimensions or items[].dimensions returns DIMENSION_VALIDATION_FAILED and registers nothing when the company books on registration; a company that defers booking meets it when the invoice is booked.",
      "No fiscal year for invoice_date returns SI_CREATE_NO_FISCAL_PERIOD and registers nothing.",
      "account_number is a STRING (\"6110\"), never a number.",
    ),
    example={
      "request": {
        "due_date": "2026-09-30",
        "invoice_date": "2026-09-01",
        "items": [{"account_number": "6110", "amount": 399.2, "description": "Kontorsmaterial", "vat_rate": 0.25}],
        "supplier_id": "7c1d…",
        "supplier_invoice_number": "F-2026-118",
      },
      "response": {
        "data": {
          "arrival_number": 118,
          "currency": "SEK",
          "inbox_item_id": "1b2c…",
          "registration_journal_entry_id": "9c1e…",
          "status": "registered",
          "supplier_invoice_id": "a9e0…",
          "total": 499,
          "total_sek": 499,
        },
        "meta": _META,
      },
    },
  ),
  input=ConvertInboxItemInput,
  output=ConvertedInboxItemOutput,
  error_codes=(
    "INBOX_ITEM_NOT_FOUND",
    "INBOX_ITEM_ALREADY_CONVERTED",
    "INBOX_ITEM_ALREADY_BOOKED",
    "INBOX_ITEM_IS_CREDIT_NOTE",
    "SUPPLIER_NOT_FOUND",
    "SI_CREATE_SLP_INVALID_ACCOUNT",
    "SI_CREATE_SLP_ACCRUAL",
    "SI_CREATE_ACCRUAL_REVERSE_CHARGE",
    "SI_REVERSE_CHARGE_ACCOUNT",
    "VAT_BREAKDOWN_MISMATCH",
    "SI_ACCRUED_COST_PERIOD_INVALID",
    "SI_ACCRUED_COST_PERIOD_LOCKED",
    "SI_PREPAID_COST_PERIOD_PAST",
    "SI_CREATE_INVALID_INPUT",
    "SI_FX_RATE_MISSING",
    "SI_CREATE_DUPLICATE_INVOICE_NUMBER",
    "SI_CREATE_NO_FISCAL_PERIOD",
    "DIMENSION_VALIDATION_FAILED",
    "SI_CREATE_FAILED",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/inbox-items/:id/convert", path_params={"id": "inbox_item_id"}),
  run=_convert,
)


INBOX_ITEM_OPERATIONS: tuple[Operation, ...] = (
  INBOX_ITEMS_LIST,
  INBOX_ITEMS_GET,
  INBOX_ITEMS_DELETE,
  INBOX_ITEMS_LIST_REMOVED,
  INBOX_ITEMS_RESTORE,
  INBOX_ITEMS_UNMATCH_TRANSACTION,
  INBOX_ITEMS_UPDATE_EXTRACTED_DATA,
  INBOX_ITEMS_CONVERT_TO_SUPPLIER_INVOICE,
)
