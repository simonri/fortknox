# ruff: noqa: E501 (the operations' prose, verbatim)
"""Supplier payment batches (betalfil; port of src/lib/operations/supplier-payment-batches.ts): preview which supplier invoices can be paid,
create a batch (a payment file the customer uploads to their bank: ISO 20022 pain.001, or Bankgirot's LB file where the bank takes no
pain.001), list and read batches, download the file, cancel a batch. The rules live in api.transactions.payments.batch_service and
batch_operations; the dashboard routes under /supplier-invoices/payment-batches call the same services.

A batch books NOTHING and settles nothing: settlement stays with mark-paid or bank matching once the bank has executed the payments.

The file download has no MCP binding on purpose: an XML payment file is not something an agent should carry through a chat transcript, and the
bank upload is a human step anyway. gnubok_get_supplier_payment_batch answers the file's name and where to download it over v1.
"""

from collections.abc import Sequence
from typing import Annotated, Any, Literal

from pydantic import Field

from api.bookkeeping.rows import pg_row, pg_value
from api.common.invariants.zod import IsoDateSchema
from api.common.js_regex import js_re
from api.common.shared_types import SupplierPaymentBatchFormat
from api.common.zod import OMIT, ZBool, ZCoerceInt, ZInt, ZMoney, ZodModel, ZString, gt, gte, lte, max_len, min_len, regex, uuid
from api.money import ORE_TOLERANCE, to_double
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
from api.transactions.payments.batch_operations import (
  PaymentBatchOperationContext,
  cancel_payment_batch,
  create_payment_batch,
  download_payment_batch_file,
  get_payment_batch,
  list_payment_batches,
  payee_of,
)
from api.transactions.payments.batch_service import preview_supplier_payment_batch, supplier_payment_batch_filename
from api.transactions.payments.supplier_payee import format_payee_label

type _Uuid = Annotated[ZString, uuid()]
type _ContentType = Literal["application/xml", "text/plain"]
type _Status = Literal["created", "cancelled"]

_JS_SPACES = js_re(r"\s+")

# src/lib/api/v1/pagination.ts MAX_LIMIT and DEFAULT_LIMIT.
_MAX_LIMIT = 100
_DEFAULT_LIMIT = 50

_FORMAT = "Deprecated and ignored: the company's bank decides the file form. pain001 (ISO 20022 pain.001.001.03) everywhere except Svea Bank, which takes only bg_lb (Bankgirot's LB file). The preview and create answers name it in format."
_FILE_FORMAT = "pain001: ISO 20022 pain.001.001.03 XML. bg_lb: Bankgirot's LB file (80-character records, ISO 8859-1), for Svea Bank, which takes no pain.001."


def _batch_context(ctx: OperationContext) -> PaymentBatchOperationContext:
  return PaymentBatchOperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user_id, log=ctx.log)


def _file_content_type(format_: SupplierPaymentBatchFormat) -> _ContentType:
  """The content type of a batch's file, without the charset (charset says that)."""
  return "text/plain" if format_ == "bg_lb" else "application/xml"


class BatchInput(ZodModel):
  supplier_payment_batch_id: _Uuid = Field(description="The payment batch id (supplier_payment_batch_id from the list or create answer).")


class PayingAccountOutput(ZodModel):
  """The company account the file pays from, as refusals name it (api.transactions.payments.paying_account)."""

  cash_account_id: _Uuid | None = Field(description="cash_accounts.id; null for a company without cash accounts.")
  name: ZString | None
  ledger_account: ZString = Field(description="The BAS account the salary verifikat credits the net pay on, e.g. 1930.")
  iban_last4: ZString | None = Field(description="The last four characters of the IBAN the file would pay from; null when it has none.")


class PayeeOutput(ZodModel):
  type: Literal["bankgiro", "plusgiro", "bank_account"]
  label: ZString = Field(description='Display form, e.g. "BG 5050-1055".')


class ReferenceOutput(ZodModel):
  type: Literal["ocr", "invoice_number"]
  value: ZString


class BatchSummaryOutput(ZodModel):
  supplier_payment_batch_id: _Uuid
  format: SupplierPaymentBatchFormat = Field(description=_FILE_FORMAT)
  status: _Status
  currency: ZString
  total_amount: ZMoney
  item_count: ZInt
  settled_count: ZInt = Field(description="Member invoices with nothing left to pay, from the live invoices (paid via mark-paid or bank matching).")
  msg_id: ZString = Field(description="pain.001 MsgId, fixed at creation; the bank de-duplicates on it. An LB file carries no MsgId.")
  file_generated_at: ZString | None = Field(description="Last download of the file, or null if never downloaded.")
  download_count: ZInt
  created_at: ZString
  cancelled_at: ZString | None
  supplier_invoice_ids: list[_Uuid]


def _to_summary(batch: Fields, settled_count: int, supplier_invoice_ids: Sequence[Any]) -> Fields:
  row = pg_row(batch)
  return {
    "supplier_payment_batch_id": row["id"],
    "format": row["format"],
    "status": row["status"],
    "currency": row["currency"],
    "total_amount": row["total_amount"],
    "item_count": row["item_count"],
    "settled_count": settled_count,
    "msg_id": row["msg_id"],
    "file_generated_at": row["file_generated_at"],
    "download_count": row["download_count"] or 0,
    "created_at": row["created_at"],
    "cancelled_at": row["cancelled_at"],
    "supplier_invoice_ids": [str(id_) for id_ in supplier_invoice_ids],
  }


_FILE_PATH = "/api/v1/companies/{companyId}/supplier-payment-batches/{supplier_payment_batch_id}/file"

_META: Fields = {"request_id": "req_…", "api_version": "2026-05-12"}
_EXAMPLE_SUMMARY: Fields = {
  "supplier_payment_batch_id": "5b0c…",
  "format": "pain001",
  "status": "created",
  "currency": "SEK",
  "total_amount": 12500,
  "item_count": 2,
  "settled_count": 0,
  "msg_id": "FORTKNOX-5566778899-B5B0C1A2F",
  "file_generated_at": None,
  "download_count": 0,
  "created_at": "2026-09-25T09:00:00Z",
  "cancelled_at": None,
  "supplier_invoice_ids": ["9e2f…", "0a7d…"],
}


def mask_iban(iban: str) -> str:
  """Country and check digits plus the last four: enough to recognise the account."""
  compact = _JS_SPACES.sub("", iban)
  if len(compact) < 8:
    return "****" if compact else ""
  return f"{compact[:4]} **** {compact[-4:]}"


class PreviewInput(ZodModel):
  format: SupplierPaymentBatchFormat = Field(default=OMIT, description=_FORMAT)
  supplier_invoice_ids: Annotated[list[_Uuid], min_len(1), max_len(100)] = Field(description="The supplier invoices to evaluate (supplier_invoice_id), 1-100.")


class EligibleInvoiceOutput(ZodModel):
  supplier_invoice_id: _Uuid
  supplier_name: ZString
  # Null when the invoice has no supplier number; it then pays by its OCR.
  supplier_invoice_number: ZString | None
  amount: ZMoney
  payment_date: ZString
  payee: PayeeOutput
  reference: ReferenceOutput
  warnings: list[
    Annotated[
      Literal["unattested", "already_batched", "ocr_invalid", "payee_city_missing"],
      Field(
        description="unattested: not attested yet; already_batched: sits in another active batch; ocr_invalid: the OCR fails its check digit, so the invoice number is sent as a message instead; payee_city_missing: the supplier has no city, which some banks (Swedbank) reject."
      ),
    ]
  ]
  active_supplier_payment_batch_id: _Uuid | None


class ExcludedInvoiceOutput(ZodModel):
  supplier_invoice_id: ZString
  reason: Literal[
    "not_payable",
    "nothing_remaining",
    "credit_note",
    "foreign_currency",
    "payee_missing",
    "payee_invalid",
    "reference_missing",
    "attest_required",
    "auto_debit",
    "payee_unconfirmed",
    "payee_rejected",
    "not_found",
    "in_bank_payment",
    "swedbank_iso2_giro_payee",
    "lb_bank_account_payee",
  ]


class PreviewOutput(ZodModel):
  eligible: list[EligibleInvoiceOutput]
  excluded: list[ExcludedInvoiceOutput]
  format: SupplierPaymentBatchFormat = Field(description="The file form the company's bank takes, which create will write.")
  total_amount: ZMoney
  currency: Literal["SEK"]
  debtor_ok: ZBool
  debtor_missing: Literal["iban", "bic", "org_number", "swedbank_ids", "nordea_signer_id", "nordea_agreement_id", "bankgiro"] | None
  debtor_account: PayingAccountOutput | None = Field(description="With debtor_missing iban or bic: the paying account that lacks it. Null otherwise.")


async def _preview(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  preview = pg_value(await preview_supplier_payment_batch(ctx.session, ctx.company_id, {"ids": input_["supplier_invoice_ids"]}))
  eligible = [
    {
      "supplier_invoice_id": line["id"],
      "supplier_name": line["supplier_name"],
      "supplier_invoice_number": line["invoice_number"],
      "amount": line["amount"],
      "payment_date": line["payment_date"],
      "payee": line["payee"],
      "reference": line["reference"],
      "warnings": line["warnings"],
      "active_supplier_payment_batch_id": line["active_batch_id"],
    }
    for line in preview["eligible"]
  ]
  return OperationOutcome(
    ok=True,
    data={
      "eligible": eligible,
      "excluded": [{"supplier_invoice_id": line["id"], "reason": line["reason"]} for line in preview["excluded"]],
      "format": preview["format"],
      "total_amount": preview["total"],
      "currency": "SEK",
      "debtor_ok": preview["debtor_ok"],
      "debtor_missing": preview.get("debtor_missing"),
      "debtor_account": preview.get("debtor_account"),
    },
  )


class CreateItemInput(ZodModel):
  supplier_invoice_id: _Uuid
  amount: Annotated[ZMoney, gt(0)] = Field(default=OMIT, description="Amount to pay in SEK; defaults to the invoice's remaining amount. Never above it.")
  payment_date: IsoDateSchema = Field(
    default=OMIT,
    description="Execution date YYYY-MM-DD; defaults to the due date, the banking day before it when it falls on a weekend or holiday, or today when that has passed.",
  )


class ExpectedPayeeInput(ZodModel):
  supplier_invoice_id: _Uuid
  payee_fingerprint: Annotated[ZString, regex(r"^[0-9a-f]{64}$")] = Field(description="items[].payee.fingerprint from a dry run.")
  amount: Annotated[ZMoney, gt(0)]


class CreateInput(ZodModel):
  format: SupplierPaymentBatchFormat = Field(default=OMIT, description=_FORMAT)
  items: Annotated[list[CreateItemInput], min_len(1), max_len(100)] = Field(description="One line per supplier invoice, 1-100.")
  confirm_already_batched: ZBool = Field(
    default=OMIT, description="true includes invoices that already sit in another active batch (pays them twice if both files are uploaded)."
  )
  expected_payees: Annotated[list[ExpectedPayeeInput], max_len(100)] = Field(
    default=OMIT,
    description="Optional lock: per invoice the payee fingerprint and amount a dry run showed. Create refuses with 409 SI_BATCH_PAYEE_CHANGED if either changed. Staging over MCP fills this in itself.",
  )


class CreatedFileOutput(ZodModel):
  filename: ZString
  download: ZString


class CreateOutput(ZodModel):
  supplier_payment_batch_id: _Uuid
  msg_id: ZString
  format: SupplierPaymentBatchFormat = Field(description=_FILE_FORMAT)
  status: Literal["created"]
  currency: ZString
  total_amount: ZMoney
  item_count: ZInt
  created_at: ZString
  file: CreatedFileOutput


async def _create(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  outcome = await create_payment_batch(_batch_context(ctx), input_, dry_run=dry_run)
  if not outcome.ok or outcome.dry_run:
    return outcome
  batch = pg_row(outcome.data)
  return OperationOutcome(
    ok=True,
    created=True,
    data={
      "supplier_payment_batch_id": batch["id"],
      "msg_id": batch["msg_id"],
      "format": batch["format"],
      "status": "created",
      "currency": batch["currency"],
      "total_amount": batch["total_amount"],
      "item_count": batch["item_count"],
      "created_at": batch["created_at"],
      "file": {"filename": supplier_payment_batch_filename(outcome.data), "download": _FILE_PATH},
    },
  )


def _create_title(input_: Fields, _preview: Fields | None = None) -> str:
  items = input_.get("items")
  count = len(items) if isinstance(items, list) else 0
  return f"Ny betalfil: {count} {'leverantörsfaktura' if count == 1 else 'leverantörsfakturor'}"


def _pin_payees(input_: Fields, preview: Fields) -> Fields:
  """The approver approves the payees and amounts the preview showed; the commit refuses (SI_BATCH_PAYEE_CHANGED) if a supplier's payment
  details or the amount changed in between, rather than paying the new account. Fingerprints only: no account number lands in the params."""
  items = preview.get("items")
  return {
    **input_,
    "expected_payees": [
      {
        "supplier_invoice_id": str(item["supplier_invoice_id"]),
        "payee_fingerprint": str((item.get("payee") or {}).get("fingerprint") or ""),
        "amount": to_double(item["amount"]),
      }
      for item in (items if isinstance(items, list) else [])
    ],
  }


class ListInput(ZodModel):
  status: Literal["created", "cancelled", "all"] = Field(default="all", description="created (active), cancelled, or all (default).")
  limit: Annotated[ZCoerceInt, gte(1), lte(_MAX_LIMIT)] = Field(default=_DEFAULT_LIMIT, description=f"Page size, 1-{_MAX_LIMIT} (default {_DEFAULT_LIMIT}).")
  cursor: ZString = Field(default=OMIT, description="next_cursor from the previous page. Omit for the first page.")


class ListOutput(ZodModel):
  supplier_payment_batches: list[BatchSummaryOutput]
  next_cursor: ZString | None


async def _list(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  outcome = await list_payment_batches(_batch_context(ctx), input_)
  if not outcome.ok:
    return outcome
  progress = outcome.data["progress"]
  batches = [
    _to_summary(batch, progress.settled_counts.get(str(batch["id"]), 0), progress.invoice_ids_by_batch.get(str(batch["id"]), []))
    for batch in outcome.data["batches"]
  ]
  return OperationOutcome(ok=True, data={"supplier_payment_batches": batches, "next_cursor": outcome.data["next_cursor"]})


class BatchItemOutput(ZodModel):
  supplier_payment_batch_item_id: _Uuid
  supplier_invoice_id: _Uuid
  supplier_invoice_number: ZString | None
  arrival_number: ZInt | None
  amount: ZMoney
  payment_date: ZString
  payee_name: ZString
  payee: PayeeOutput
  reference: ReferenceOutput
  invoice_status: ZString | None = Field(description="The invoice's status now (live), not at batch creation.")
  remaining_amount: ZMoney | None = Field(description="What is left to pay on the invoice now (live).")
  settled: ZBool


class BatchDebtorOutput(ZodModel):
  name: ZString
  iban: ZString = Field(description="The company account the batch pays from, masked to country, check digits and the last four.")
  bic: ZString


class BatchDownloadOutput(ZodModel):
  filename: ZString
  content_type: _ContentType
  available: ZBool = Field(description="false for a cancelled batch: its file is no longer served.")
  download: ZString = Field(description="The v1 path that returns the file (GET, suppliers:write). Not served over MCP.")


class BatchDetailOutput(BatchSummaryOutput):
  debtor: BatchDebtorOutput
  items: list[BatchItemOutput]
  file: BatchDownloadOutput


def _to_item(item: Fields) -> Fields:
  invoice = item["invoice"] or {}
  remaining = invoice.get("remaining_amount")
  return pg_row(
    {
      "supplier_payment_batch_item_id": item["id"],
      "supplier_invoice_id": item["supplier_invoice_id"],
      "supplier_invoice_number": invoice.get("supplier_invoice_number"),
      "arrival_number": invoice.get("arrival_number"),
      "amount": item["amount"],
      "payment_date": item["payment_date"],
      "payee_name": item["payee_name"],
      "payee": {"type": item["payee_type"], "label": format_payee_label(payee_of(item))},
      "reference": {"type": item["reference_type"], "value": item["reference"]},
      "invoice_status": invoice.get("status"),
      "remaining_amount": remaining,
      "settled": remaining is not None and remaining <= ORE_TOLERANCE,
    }
  )


async def _get(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  outcome = await get_payment_batch(_batch_context(ctx), input_["supplier_payment_batch_id"])
  if not outcome.ok:
    return outcome
  batch = outcome.data["batch"]
  items = [_to_item(item) for item in outcome.data["items"]]
  debtor = batch["debtor_snapshot"] or {}
  return OperationOutcome(
    ok=True,
    data={
      **_to_summary(batch, sum(item["settled"] for item in items), [item["supplier_invoice_id"] for item in items]),
      "debtor": {
        "name": debtor.get("name") or "",
        # Masked: the read is suppliers:read, a default scope. The file (a suppliers:write download) carries the full debtor account.
        "iban": mask_iban(debtor.get("iban") or ""),
        "bic": debtor.get("bic") or "",
      },
      "items": items,
      "file": {
        "filename": supplier_payment_batch_filename(batch),
        "content_type": _file_content_type(batch["format"]),
        "available": batch["status"] != "cancelled",
        "download": _FILE_PATH,
      },
    },
  )


class BatchFileOutput(ZodModel):
  supplier_payment_batch_id: _Uuid
  format: SupplierPaymentBatchFormat = Field(description=_FILE_FORMAT)
  filename: ZString
  content_type: _ContentType
  charset: Literal["utf-8", "iso-8859-1"] = Field(description="How content becomes the bytes the bank takes.")
  content: ZString
  sha256: ZString = Field(description="Lowercase hex SHA-256 over the file bytes as encoded for the bank (UTF-8 for pain001, ISO 8859-1 for bg_lb).")
  msg_id: ZString
  item_count: ZInt
  total_amount: ZMoney
  currency: ZString
  download_count: ZInt = Field(description="Downloads including this one.")


async def _file(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  outcome = await download_payment_batch_file(_batch_context(ctx), input_["supplier_payment_batch_id"])
  if not outcome.ok:
    return outcome
  file = outcome.data
  batch = pg_row(file["batch"])
  return OperationOutcome(
    ok=True,
    data={
      "supplier_payment_batch_id": batch["id"],
      "format": batch["format"],
      "filename": file["filename"],
      "content_type": _file_content_type(batch["format"]),
      "charset": file["charset"],
      "content": file["content"],
      "sha256": file["sha256"],
      "msg_id": batch["msg_id"],
      "item_count": batch["item_count"],
      "total_amount": batch["total_amount"],
      "currency": batch["currency"],
      "download_count": file["download_count"],
    },
  )


class CancelOutput(ZodModel):
  supplier_payment_batch_id: _Uuid
  status: Literal["cancelled"]
  cancelled_at: ZString | None


async def _cancel(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  outcome = await cancel_payment_batch(_batch_context(ctx), input_["supplier_payment_batch_id"], dry_run=dry_run)
  if not outcome.ok or outcome.dry_run:
    return outcome
  batch = pg_row(outcome.data)
  return OperationOutcome(ok=True, data={"supplier_payment_batch_id": batch["id"], "status": "cancelled", "cancelled_at": batch["cancelled_at"]})


SUPPLIER_PAYMENT_BATCHES_PREVIEW = Operation(
  id="supplier-payment-batches.preview",
  kind="read",
  scope="suppliers:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="Check which supplier invoices can go into a payment file (betalfil), with amounts, payees and warnings.",
    description="Evaluates the given supplier invoices exactly as create will: eligible lines with the default amount (the remaining amount), payment date (the due date, the banking day before it when it falls on a weekend or holiday, or today when that has passed), payee (bankgiro, plusgiro or bank account from the supplier) and reference (OCR when valid, else the invoice number), plus non-blocking warnings; excluded invoices with the reason; the file form the company's bank takes (format: pain001, or bg_lb for Svea Bank); and whether the company's own bank details are complete. The file pays from the company's primary bank account, the account salaries are booked on, with that account's IBAN and BIC; org number, and the bankgiro an LB file is sent from, come from company settings. Reads only; creates nothing.",
    use_when="Before creating a payment batch, to see what would be paid and what blocks it.",
    do_not_use_for="Creating the batch (POST /supplier-payment-batches) or listing unpaid supplier invoices (GET /supplier-invoices).",
    pitfalls=(
      "Excluded reasons: not_payable (draft, paid, credited...), nothing_remaining, credit_note, foreign_currency (only SEK), payee_missing / payee_invalid (fix the supplier's bankgiro, plusgiro or clearing + account number), reference_missing (no valid OCR and no supplier invoice number: add one of them to the invoice), payee_unconfirmed / payee_rejected (the invoice states bank details the supplier card lacks and a person has not approved them, or rejected them: a person decides in Fortknox under Att göra; gnubok_confirm_supplier_payee stages the approval), attest_required (the attest policy of the company requires attest for the invoice and it has not been given: an attester approves it first), not_found, in_bank_payment, swedbank_iso2_giro_payee (the company pays through Swedbank, whose ISO 2.0 file agreement pays to bank accounts only: a supplier with a bankgiro or plusgiro is left out; pay those invoices with a bank payment or in the internet bank), lb_bank_account_payee (the company's bank takes only an LB file, which here pays to bankgiro and plusgiro only: a supplier paid to a bank account is left out; pay it in the internet bank).",
      "debtor_ok false means create will refuse with SI_BATCH_DEBTOR_INCOMPLETE: debtor_missing names what to fill in (iban or bic: the paying account, named in debtor_account, has no IBAN or its bank cannot be determined; fill it in on that account under Inställningar → Fakturor, Bankkonton för kundfakturor, or make another account primary under Inställningar → Bokföring. org_number, swedbank_ids: a Swedbank company's swedbank_signer_id and swedbank_corporate_pay_id, which Swedbank assigns and refuses a file without, nordea_signer_id and nordea_agreement_id: a Nordea company's Signer ID and CCM agreement id, which Nordea assigns and refuses a file without (nordea_signer_id is named while the Signer ID is missing, nordea_agreement_id when only the agreement id is), or bankgiro: the company's bankgiro, which an LB file is sent from).",
      "already_batched is a warning here but a refusal at create unless confirm_already_batched is true: paying the same invoice twice is the risk.",
      "Only SEK invoices; at most 100 per call.",
    ),
    example={
      "request": {"supplier_invoice_ids": ["9e2f…"]},
      "response": {
        "data": {
          "eligible": [
            {
              "supplier_invoice_id": "9e2f…",
              "supplier_name": "Derome Bygg AB",
              "supplier_invoice_number": "CD3014794407",
              "amount": 737.5,
              "payment_date": "2026-10-01",
              "payee": {"type": "bankgiro", "label": "BG 5050-1055"},
              "reference": {"type": "invoice_number", "value": "CD3014794407"},
              "warnings": ["payee_city_missing"],
              "active_supplier_payment_batch_id": None,
            }
          ],
          "excluded": [],
          "format": "pain001",
          "total_amount": 737.5,
          "currency": "SEK",
          "debtor_ok": True,
          "debtor_missing": None,
          "debtor_account": None,
        },
        "meta": _META,
      },
    },
  ),
  input=PreviewInput,
  output=PreviewOutput,
  http=OperationHttpBinding(
    method="POST",
    path="/api/v1/companies/:companyId/supplier-payment-batches/preview",
  ),
  mcp=OperationMcpBinding(
    name="gnubok_preview_supplier_payment_batch",
    title="Preview Supplier Payment Batch",
    description="Check which supplier invoices can go into a betalfil (pain.001; LB for Svea Bank): per invoice the amount, date, payee, reference and warnings, or why it is excluded, and whether the company bank details are complete. Read-only; call before gnubok_create_supplier_payment_batch.",
    keywords=(
      "betalfil",
      "betala leverantörer",
      "betalningsfil",
      "pain.001",
      "LB-fil",
      "leverantörsbetalning",
      "utbetalning",
      "förhandsgranska betalfil",
    ),
  ),
  run=_preview,
)


SUPPLIER_PAYMENT_BATCHES_CREATE = Operation(
  id="supplier-payment-batches.create",
  kind="write",
  scope="suppliers:write",
  risk="high",
  reversible=False,
  docs=OperationDocs(
    summary="Create a supplier payment file (betalfil: pain.001, or an LB file for Svea Bank) for one or more supplier invoices.",
    description="Creates a payment batch: an immutable snapshot of one credit transfer per invoice (amount, payment date, the supplier's bankgiro / plusgiro / bank account, OCR or invoice-number reference) and the company's own bank details as debtor, with a pain.001 MsgId fixed at creation. The file takes the form the company's bank accepts (format: pain001, or bg_lb, Bankgirot's LB file, for Svea Bank, which takes no pain.001). Every invoice is re-read and re-checked inside one transaction, so an invoice settled or already batched meanwhile is refused. Books nothing and marks nothing paid. Download the file with GET /supplier-payment-batches/{id}/file and upload it in the bank, where the payments are signed; afterwards settle each invoice with mark-paid or bank matching. Idempotent. Dry-runnable.",
    use_when="The user wants to pay approved supplier invoices through their bank's file upload (typically the weekly or monthly payment run).",
    do_not_use_for="Marking invoices paid (POST /supplier-invoices/{id}/mark-paid), paying salaries (salary-runs/{id}/payment-file) or sending anything to the bank: this only produces the file.",
    pitfalls=(
      "Money leaves the company's account once the file is uploaded and signed in the bank: preview first (POST /supplier-payment-batches/preview) and check amounts and payees.",
      "An invoice already in an active batch answers 409 SI_BATCH_DUPLICATE_INVOICE with details.invoices; resend with confirm_already_batched true only when paying it twice is intended, otherwise cancel the old batch.",
      "Incomplete company bank details answer 400 SI_BATCH_DEBTOR_INCOMPLETE; details.missing is iban, bic, org_number, swedbank_ids, nordea_signer_id, nordea_agreement_id or bankgiro. iban and bic concern the paying account, the company's primary bank account (the one salaries are booked on), named in details.account: fill in its IBAN or BIC under Inställningar → Fakturor, Bankkonton för kundfakturor. The rest are company settings: swedbank_ids means a Swedbank company lacks swedbank_signer_id or swedbank_corporate_pay_id, nordea_signer_id that a Nordea company lacks its Signer ID, nordea_agreement_id that it has the Signer ID but lacks its CCM agreement id, bankgiro that a Svea Bank company lacks the bankgiro its LB file is sent from.",
      "An ineligible invoice fails the whole request with 400 SI_BATCH_INELIGIBLE_INVOICE and a reason per invoice; amount above the remaining amount answers 400 SI_BATCH_AMOUNT_EXCEEDS_REMAINING.",
      "A Swedbank company (swedbank_signer_id set, or swedbank_ids missing) can only pay bank accounts in a file: a bankgiro or plusgiro payee is ineligible with reason swedbank_iso2_giro_payee. A Svea Bank company's LB file pays bankgiro and plusgiro only: a bank-account payee is ineligible with reason lb_bank_account_payee. Leave those invoices out (the preview already does) and create the batch with the rest.",
      "A payment_date in the past is moved to today (banks reject passed execution dates). Only SEK invoices; at most 100 per batch.",
      "Between two requests (dry run, then create) a supplier's bank details can change: pass expected_payees from the dry run's items (payee.fingerprint, amount) and create answers 409 SI_BATCH_PAYEE_CHANGED instead of paying a changed account. A staged MCP create is pinned this way automatically.",
    ),
    example={
      "request": {"items": [{"supplier_invoice_id": "9e2f…"}, {"supplier_invoice_id": "0a7d…", "amount": 5000}]},
      "response": {
        "data": {
          "supplier_payment_batch_id": "5b0c…",
          "msg_id": "FORTKNOX-5566778899-B5B0C1A2F",
          "format": "pain001",
          "status": "created",
          "currency": "SEK",
          "total_amount": 12500,
          "item_count": 2,
          "created_at": "2026-09-25T09:00:00Z",
          "file": {
            "filename": "betalfil_20260925_5b0c1a2f.xml",
            "download": "/api/v1/companies/{companyId}/supplier-payment-batches/{supplier_payment_batch_id}/file",
          },
        },
        "meta": _META,
      },
    },
  ),
  input=CreateInput,
  output=CreateOutput,
  error_codes=(
    "SI_BATCH_DEBTOR_INCOMPLETE",
    "SI_BATCH_INELIGIBLE_INVOICE",
    "SI_BATCH_INVALID_AMOUNT",
    "SI_BATCH_AMOUNT_EXCEEDS_REMAINING",
    "SI_BATCH_DUPLICATE_INVOICE",
    "SI_BATCH_PAYEE_CHANGED",
    "SI_BATCH_CREATE_FAILED",
  ),
  http=OperationHttpBinding(
    method="POST",
    path="/api/v1/companies/:companyId/supplier-payment-batches",
  ),
  mcp=OperationMcpBinding(
    name="gnubok_create_supplier_payment_batch",
    title="Create Supplier Payment Batch",
    description="Stage a betalfil (pain.001, or an LB file for Svea Bank) for supplier invoices: one payment per invoice to the supplier's bankgiro/plusgiro/account. Books nothing; money moves only when the file is uploaded and signed in the bank. Run gnubok_preview_supplier_payment_batch first.",
    keywords=(
      "betalfil",
      "skapa betalfil",
      "betala leverantörsfakturor",
      "betalningsfil",
      "pain.001",
      "LB-fil",
      "leverantörsbetalning",
      "betalningsuppdrag",
    ),
    stage=OperationStage(pending_type="create_supplier_payment_batch", title=_create_title, pin_params=_pin_payees),
  ),
  run=_create,
)


SUPPLIER_PAYMENT_BATCHES_LIST = Operation(
  id="supplier-payment-batches.list",
  kind="read",
  scope="suppliers:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="List supplier payment batches (betalfiler), newest first, with settlement progress.",
    description="Returns the company's payment batches, newest first, cursor-paginated: status, total, item count, how many member invoices are settled (derived from the live invoices), download count and the member supplier_invoice_ids. Pass next_cursor from the answer as cursor to get the next page; it is null on the last page.",
    use_when="Checking which betalfiler exist, whether one has been downloaded, or which invoices are already in an active batch.",
    do_not_use_for="The lines of one batch (GET /supplier-payment-batches/{id}).",
    pitfalls=(
      "next_cursor rides in data (not meta): pass it back as ?cursor= until it is null.",
      "settled_count counts invoices with nothing left to pay, however they were settled; a created batch is not proof the bank executed it.",
    ),
    example={"response": {"data": {"supplier_payment_batches": [_EXAMPLE_SUMMARY], "next_cursor": None}, "meta": _META}},
  ),
  input=ListInput,
  output=ListOutput,
  http=OperationHttpBinding(
    method="GET",
    path="/api/v1/companies/:companyId/supplier-payment-batches",
  ),
  mcp=OperationMcpBinding(
    name="gnubok_list_supplier_payment_batches",
    title="List Supplier Payment Batches",
    description="List betalfiler (supplier payment batches), newest first: status, total, settled count, download count and member supplier_invoice_ids. Paginate with cursor = next_cursor.",
    keywords=(
      "betalfiler",
      "lista betalfiler",
      "leverantörsbetalningar",
      "betalningsfiler",
    ),
  ),
  run=_list,
)


SUPPLIER_PAYMENT_BATCHES_GET = Operation(
  id="supplier-payment-batches.get",
  kind="read",
  scope="suppliers:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="Read one supplier payment batch (betalfil) with its lines and live settlement.",
    description="Returns the batch, the company bank details it debits (as snapshotted at creation), and one line per invoice: amount, payment date, payee, reference, and the invoice's live status and remaining amount. file names the download filename, its content type and the v1 path that serves the file (available only while the batch is not cancelled).",
    use_when="Checking what a betalfil pays, or which of its invoices are settled.",
    do_not_use_for="Getting the file itself: GET /supplier-payment-batches/{id}/file.",
    pitfalls=("The payee and amount per line are the snapshot the file pays, even if the supplier's details changed since.",),
    example={
      "response": {
        "data": {
          **_EXAMPLE_SUMMARY,
          "debtor": {"name": "Testbolaget AB", "iban": "SE35 **** 0003", "bic": "ESSESESS"},
          "items": [
            {
              "supplier_payment_batch_item_id": "71c4…",
              "supplier_invoice_id": "9e2f…",
              "supplier_invoice_number": "CD3014794407",
              "arrival_number": 12,
              "amount": 7500,
              "payment_date": "2026-10-01",
              "payee_name": "Derome Bygg AB",
              "payee": {"type": "bankgiro", "label": "BG 5050-1055"},
              "reference": {"type": "invoice_number", "value": "CD3014794407"},
              "invoice_status": "approved",
              "remaining_amount": 7500,
              "settled": False,
            }
          ],
          "file": {
            "filename": "betalfil_20260925_5b0c1a2f.xml",
            "content_type": "application/xml",
            "available": True,
            "download": "/api/v1/companies/{companyId}/supplier-payment-batches/{supplier_payment_batch_id}/file",
          },
        },
        "meta": _META,
      }
    },
  ),
  input=BatchInput,
  output=BatchDetailOutput,
  error_codes=("SI_BATCH_NOT_FOUND",),
  http=OperationHttpBinding(method="GET", path="/api/v1/companies/:companyId/supplier-payment-batches/:id", path_params={"id": "supplier_payment_batch_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_get_supplier_payment_batch",
    title="Get Supplier Payment Batch",
    description="Read one betalfil: its lines (amount, date, payee, reference), each invoice's live status, and the file name. The file itself is not returned here: the user downloads it in Fortknox or over the v1 file endpoint.",
    keywords=(
      "betalfil",
      "visa betalfil",
      "betalfilens rader",
      "leverantörsbetalning",
    ),
  ),
  run=_get,
)


SUPPLIER_PAYMENT_BATCHES_FILE = Operation(
  id="supplier-payment-batches.file",
  kind="read",
  # A write scope on a GET, deliberately: the download stamps the batch (file_generated_at, download_count) as the dashboard's does, and the
  # file is the payment instruction itself, so a read-only key does not get it (the dashboard route is require_write for the same reasons).
  scope="suppliers:write",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="Download the payment file (pain.001, or the LB file for Svea Bank) of a supplier payment batch.",
    description="Returns the batch's payment file inline as `content` (a string), with filename, content_type, charset and sha256, in the same shape as the salary payment file: pain.001 XML written as UTF-8, or Bankgirot's LB file (format bg_lb, text/plain) written as ISO 8859-1. The file regenerates from the stored batch, so every download is byte-identical (same MsgId) and the bank's duplicate detection works. Each call records the download on the batch (file_generated_at, download_count). Upload the file in the bank's file channel, where the payments are signed; nothing is sent to the bank by this call and nothing is booked.",
    use_when="The batch is created and the user (or their payment operator) needs the file to upload in the bank.",
    do_not_use_for="Creating the batch (POST /supplier-payment-batches) or marking invoices paid (mark-paid after the bank executed).",
    pitfalls=(
      "Write `content` to `filename` in `charset` (UTF-8 for pain001, ISO 8859-1 for bg_lb with its CRLF line endings), exactly as returned; do not re-indent or re-encode the file.",
      "A cancelled batch answers 409 SI_BATCH_CANCELLED: its file is never served again.",
      "Uploading the same file twice is caught by most banks through the MsgId, but not all: check download_count and the bank before re-uploading.",
      "Needs suppliers:write although it is a GET: the file is a payment instruction and the download is recorded.",
    ),
    example={
      "response": {
        "data": {
          "supplier_payment_batch_id": "5b0c…",
          "format": "pain001",
          "filename": "betalfil_20260925_5b0c1a2f.xml",
          "content_type": "application/xml",
          "charset": "utf-8",
          "content": '<?xml version="1.0" encoding="UTF-8"?><Document xmlns="urn:iso:std:iso:20022:tech:xsd:pain.001.001.03">…',
          "sha256": "3f9a…",
          "msg_id": "FORTKNOX-5566778899-B5B0C1A2F",
          "item_count": 2,
          "total_amount": 12500,
          "currency": "SEK",
          "download_count": 1,
        },
        "meta": _META,
      }
    },
  ),
  input=BatchInput,
  output=BatchFileOutput,
  error_codes=(
    "SI_BATCH_NOT_FOUND",
    "SI_BATCH_CANCELLED",
  ),
  http=OperationHttpBinding(
    method="GET", path="/api/v1/companies/:companyId/supplier-payment-batches/:id/file", path_params={"id": "supplier_payment_batch_id"}
  ),
  run=_file,
)


SUPPLIER_PAYMENT_BATCHES_CANCEL = Operation(
  id="supplier-payment-batches.cancel",
  kind="write",
  scope="suppliers:write",
  risk="medium",
  reversible=False,
  docs=OperationDocs(
    summary="Cancel (makulera) a supplier payment batch.",
    description="Marks an active batch cancelled: Fortknox stops serving its file and its invoices can go into a new batch. The batch and its lines are kept (they are underlag for the payment instruction). A file already uploaded to the bank is NOT recalled: stop those payments in the bank. Cannot be undone; create a new batch instead. Idempotent. Dry-runnable.",
    use_when="A betalfil was created by mistake or with wrong amounts, before (or instead of) uploading it.",
    do_not_use_for="Stopping a payment the bank already has (do that in the bank) or un-paying an invoice.",
    pitfalls=(
      "An already cancelled batch answers 409 SI_BATCH_ALREADY_CANCELLED.",
      "download_count above 0 means the file may already be at the bank: check there too.",
    ),
    example={"response": {"data": {"supplier_payment_batch_id": "5b0c…", "status": "cancelled", "cancelled_at": "2026-09-25T10:00:00Z"}, "meta": _META}},
  ),
  input=BatchInput,
  output=CancelOutput,
  error_codes=(
    "SI_BATCH_NOT_FOUND",
    "SI_BATCH_ALREADY_CANCELLED",
  ),
  http=OperationHttpBinding(
    method="POST", path="/api/v1/companies/:companyId/supplier-payment-batches/:id/cancel", path_params={"id": "supplier_payment_batch_id"}
  ),
  mcp=OperationMcpBinding(
    name="gnubok_cancel_supplier_payment_batch",
    title="Cancel Supplier Payment Batch",
    description="Stage cancelling a betalfil: Fortknox stops serving its file and frees its invoices for a new batch. A file already uploaded to the bank is not recalled; stop it in the bank too. Cannot be undone.",
    keywords=(
      "makulera betalfil",
      "avbryt betalfil",
      "ta bort betalfil",
      "stoppa betalning",
    ),
    stage=OperationStage(pending_type="cancel_supplier_payment_batch", title=fixed_title("Makulera betalfil")),
  ),
  run=_cancel,
)

SUPPLIER_PAYMENT_BATCH_OPERATIONS = (
  SUPPLIER_PAYMENT_BATCHES_PREVIEW,
  SUPPLIER_PAYMENT_BATCHES_CREATE,
  SUPPLIER_PAYMENT_BATCHES_LIST,
  SUPPLIER_PAYMENT_BATCHES_GET,
  SUPPLIER_PAYMENT_BATCHES_FILE,
  SUPPLIER_PAYMENT_BATCHES_CANCEL,
)
