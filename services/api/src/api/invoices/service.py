"""Invoice services. Stubs for the parts other modules need before invoicing is ported (PLAN 4.10).

The constants are stubs too: their values are copied verbatim from the TS so that request schemas built on them
(lib/api/schemas.ts) import; the invoicing executor replaces them with the real port and closes the stub rows.
"""

import dataclasses
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, TypedDict, cast, get_args
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.invoices import clear_settled as _clear_settled
from api.invoices import contrast_check as _contrast_check
from api.invoices import customer_share as _customer_share
from api.invoices import display as _display
from api.invoices import email_recipients as _email_recipients
from api.invoices import match_log as _match_log
from api.invoices import payment_accounts as _payment_accounts
from api.invoices import payment_rows as _payment_rows
from api.invoices import peppol_delivery as _peppol_delivery
from api.invoices import peppol_registration as _peppol_registration
from api.invoices import peppol_transport as _peppol_transport
from api.invoices import recurring_placeholders as _recurring_placeholders
from api.invoices import rounding as _rounding
from api.invoices import supplier_invoice_matching as _supplier_invoice_matching

# src/lib/invoices/email-recipients.ts:MAX_INVOICE_EMAIL_COPY_RECIPIENTS (ported early by invoicing.api.01)
MAX_INVOICE_EMAIL_COPY_RECIPIENTS = _email_recipients.MAX_INVOICE_EMAIL_COPY_RECIPIENTS

# src/lib/invoices/posting-account.ts:INVOICE_POSTING_ACCOUNT_REGEX (the JS source; is_balance_sheet_account is in
# build_invoice_write.py)
INVOICE_POSTING_ACCOUNT_REGEX = r"^[123]\d{3}$"


def is_invoice_line_posting_account(account: str) -> bool:
  """posting-account.ts isInvoiceLinePostingAccount at the f55bc8614 pin (ported early by platform.delta.03,
  stubs/platform.csv): what an invoice LINE may post to, class 1-3 plus the BAS interest-income groups (PH 246)."""
  from api.bookkeeping.result_account_ranges import is_bas_interest_income_account
  from api.common.zod import compile_js_regex

  return compile_js_regex(INVOICE_POSTING_ACCOUNT_REGEX).search(account) is not None or is_bas_interest_income_account(account)


# src/lib/invoices/invoice-vat-override.ts (invoicing.api.06): the vocabulary of a per-invoice VAT treatment (#2906),
# dependency-free so the request schemas share it; the rules are vat_rules.resolve_invoice_vat_rules.
type InvoiceVatTreatmentOverride = Literal["standard", "export", "reverse_charge"]
INVOICE_VAT_TREATMENT_OVERRIDES: tuple[InvoiceVatTreatmentOverride, ...] = get_args(InvoiceVatTreatmentOverride.__value__)


class InvoiceVatOverride(TypedDict):
  """What an invoice says about its own supply. Both None: the customer decides. `delivery_country` is the ISO 3166-1
  alpha-2 country the goods are transported to."""

  vat_treatment: InvoiceVatTreatmentOverride | None
  delivery_country: str | None


# src/lib/invoices/rot-rut-rules.ts (stubs: values copied verbatim)
type DeductionType = Literal["rot", "rut", "gron_teknik"]
DEDUCTION_TYPES: tuple[DeductionType, ...] = get_args(DeductionType.__value__)

type HusDeductionType = Literal["rot", "rut"]
HUS_DEDUCTION_TYPES: tuple[HusDeductionType, ...] = get_args(HusDeductionType.__value__)
ARTICLE_HOUSEWORK_TYPE_VALUES: tuple[str, ...] = (
  "ROT",
  "RUT",
  "BYGG",
  "EL",
  "GLAS_PLAT",
  "MARK_DRAN",
  "MURNING",
  "MALNING",
  "VVS",
  "STAD",
  "KLAD",
  "SNOSKOTTNING",
  "TRADGARD",
  "BARNPASS",
  "PERSONLIG_OMS",
  "FLYTT",
  "IT",
  "REPARATION",
  "MOBLERING",
  "TILLSYN",
  "TRANSPORT",
  "TVATT",
  "INSTALLATION_SOLCELLER",
  "INSTALLATION_LAGRING",
  "INSTALLATION_LADDPUNKT",
)
DEDUCTION_LINE_ERRORS: dict[str, str] = {
  "workTypeMissing": "Arbetstyp krävs på alla ROT/RUT-rader.",
  "workTypeMismatch": "Arbetstypen på raden hör inte till vald skattereduktion (ROT/RUT).",
  "hoursMissing": "Antal arbetstimmar krävs på ROT/RUT-rader (schablontjänster undantagna).",
  "gronTeknikWorkTypeMissing": "Typ av installation krävs på alla rader med skattereduktion för grön teknik.",
  "gronTeknikWorkTypeMismatch": "Typen av installation hör inte till grön teknik: välj solceller, lagring av egenproducerad elenergi eller laddningspunkt till elfordon.",  # noqa: E501
  "gronTeknikHoursMissing": "Antal arbetstimmar krävs på minst en rad per typ av installation (grön teknik). Materialrader kan lämnas utan timmar. Säljs bara material ges ingen skattereduktion: ta bort grön teknik från raden.",  # noqa: E501
  "gronTeknikMixed": "Grön teknik kan inte kombineras med ROT- eller RUT-rader på samma faktura: Skatteverket prövar dem i olika e-tjänster och ger inte båda för samma arbete. Dela upp i separata fakturor.",  # noqa: E501
}

# src/lib/invoices/rot-rut-rules.ts:DEDUCTION_TYPE_LABELS (owner value stub for bookkeeping.api.06's 1513 line texts, copied
# verbatim; pinned by tests/parity/bookkeeping/test_parity_invoice_lines.py against api06_owner_values.expected.json.gz)
DEDUCTION_TYPE_LABELS: dict[str, dict[str, str]] = {
  "rot": {"short": "ROT", "ledger": "ROT-avdrag", "noun": "ROT-avdrag", "refused": "Nekat ROT-avdrag", "capSubject": "ROT-avdraget"},
  "rut": {"short": "RUT", "ledger": "RUT-avdrag", "noun": "RUT-avdrag", "refused": "Nekat RUT-avdrag", "capSubject": "RUT-avdraget"},
  "gron_teknik": {
    "short": "Grön teknik",
    "ledger": "Skattereduktion grön teknik",
    "noun": "skattereduktion grön teknik",
    "refused": "Nekad skattereduktion grön teknik",
    "capSubject": "Skattereduktionen för grön teknik",
  },
}

# src/lib/invoices/payment-accounts.ts:NON_IBAN_CURRENCIES (ported early by invoicing.api.01)
NON_IBAN_CURRENCIES = _payment_accounts.NON_IBAN_CURRENCIES

PERIOD_PLACEHOLDER_REQUIRES_START_MESSAGE = _recurring_placeholders.PERIOD_PLACEHOLDER_REQUIRES_START_MESSAGE


@dataclass(frozen=True, slots=True)
class DeductionLineIssue:
  index: int
  field: Literal["work_type", "labor_hours", "deduction_type"]
  code: str


def find_supplier_invoice_match(transaction: Mapping[str, Any], unpaid_invoices: list[Mapping[str, Any]]) -> dict[str, Any] | None:
  """src/lib/invoices/supplier-invoice-matching.ts findSupplierInvoiceMatch: the best supplier invoice for an expense
  transaction ({supplierInvoice, confidence, matchMethod, ambiguous?}) or None (invoicing.api.12)."""
  match = _supplier_invoice_matching.find_supplier_invoice_match(transaction, unpaid_invoices)
  return dict(match) if match is not None else None


async def log_match_event(session: AsyncSession, user_id: Any, transaction_id: Any, action: str, opts: Mapping[str, Any] | None = None) -> None:
  """src/lib/invoices/match-log.ts logMatchEvent: append a payment_match_log row; never raises (ported early by
  invoicing.api.02)."""
  await _match_log.log_match_event(session, user_id, transaction_id, action, opts)


def to_single_line(text: str | None) -> str:
  """src/lib/invoices/display.ts toSingleLine: whitespace runs (line breaks included) collapsed to one space, trimmed
  (ported early by invoicing.api.01)."""
  return _display.to_single_line(text)


mentions_period_placeholder = _recurring_placeholders.mentions_period_placeholder


def parse_custom_issuance_lines(raw_body: Any) -> dict[str, Any]:
  """The user-edited issuance lines of mark-sent/send (src/lib/invoices/issuance-custom-lines.ts, ported early by
  invoicing.api.01): {ok: true, lines} (lines None when none were given) or {ok: false, error: invalid_body |
  invalid_lines | unbalanced, details}. A line on both sides and a 29xx accrual interim account are refused; the
  rows must balance to the öre (roundOre per line, summed in doubles)."""
  import re

  from api.common.api_schemas.invoices import MarkInvoiceSentSchema
  from api.common.zod import safe_parse, zod_output
  from api.money import js_math_round, round_ore_double, to_double

  if raw_body is None:
    return {"ok": True, "lines": None}
  parsed = safe_parse(MarkInvoiceSentSchema, raw_body)
  if not parsed.success:
    form: list[str] = []
    fields: dict[str, list[str]] = {}
    for issue in parsed.error.issues:
      if issue.path:
        fields.setdefault(str(issue.path[0]), []).append(issue.message)
      else:
        form.append(issue.message)
    return {"ok": False, "error": "invalid_body", "details": {"formErrors": form, "fieldErrors": fields}}
  lines = zod_output(parsed.data).get("lines")
  if not lines:
    return {"ok": True, "lines": None}
  for index, line in enumerate(lines):
    if to_double(line["debit_amount"]) > 0 and to_double(line["credit_amount"]) > 0:
      return {"ok": False, "error": "invalid_lines", "details": {"reason": "both_sides", "index": index}}
    if re.fullmatch(r"29\d{2}", line["account_number"], re.ASCII):
      return {"ok": False, "error": "invalid_lines", "details": {"reason": "accrual_interim_account", "account": line["account_number"]}}
  total_debit = 0.0
  total_credit = 0.0
  for line in lines:
    total_debit += round_ore_double(to_double(line["debit_amount"]))
    total_credit += round_ore_double(to_double(line["credit_amount"]))
  if js_math_round((total_debit - total_credit) * 100) != 0 or total_debit <= 0:
    return {"ok": False, "error": "unbalanced", "details": {"totalDebit": total_debit, "totalCredit": total_credit}}
  return {"ok": True, "lines": lines}


def get_display_total(invoice: Mapping[str, Any], company: Mapping[str, Any] | None) -> dict[str, Any]:
  """src/lib/invoices/rounding.ts getDisplayTotal: {displayed, rounding_delta, applies}. Rounding is enabled by
  `invoice.ore_rounding ?? company.ore_rounding ?? True`; it applies to SEK only, when the total has öre: displayed is
  the total rounded half away from zero, rounding_delta `Math.round((displayed - total) * 100) / 100`. Otherwise the
  total itself with delta 0. Stub (PLAN 4.10) for bookkeeping.api.06's early port of proposePaymentLines."""
  from api.invoices.rounding import get_display_total as impl

  return impl(invoice, company)


AmountToPay = _rounding.AmountToPay


def get_amount_to_pay(invoice: Mapping[str, Any], company: Mapping[str, Any] | None) -> AmountToPay:
  """The amount the customer is asked to pay: getDisplayTotal, then minus the ROT/RUT deduction (fakturamodellen)."""
  from api.invoices.rounding import get_amount_to_pay as impl

  return impl(invoice, company)


def company_with_invoice_payment_account(company: Mapping[str, Any], currency: str | None, payment_details: Any) -> Mapping[str, Any]:
  """The company settings with the payment-account fields of the invoice's currency (a EUR invoice never prints the
  SEK account)."""
  from api.invoices.payment_accounts import company_with_invoice_payment_account as impl

  return impl(company, currency, payment_details)


def customer_greeting_name(customer: Mapping[str, Any]) -> str:
  """The name a customer mail greets ("Hej Erik,"): a person's first name, a business's name, or ""."""
  from api.invoices.email_recipients import customer_greeting_name as impl

  return impl(customer)


InvoicePaymentRow = _payment_rows.InvoicePaymentRow


def build_invoice_payment_rows(*, company: Mapping[str, Any], invoice: Mapping[str, Any], lang: Literal["sv", "en"]) -> list[InvoicePaymentRow]:
  """The PDF payment box's rows (same order, budget and labels), shared with the invoice and reminder mails."""
  from api.invoices.payment_rows import build_invoice_payment_rows as impl

  return impl(company=company, invoice=invoice, lang=lang)


def is_invoice_payment_account_currency(value: Any) -> bool:
  """Whether `value` is a currency an invoice payment account can be held in (INVOICE_PAYMENT_ACCOUNT_CURRENCIES)."""
  from api.invoices.payment_accounts import is_invoice_payment_account_currency as impl

  return impl(value)


def normalize_invoice_payment_account(account: Mapping[str, Any]) -> dict[str, str | None]:
  """src/lib/invoices/payment-accounts.ts normalizeInvoicePaymentAccount: the ten InvoicePaymentAccount keys trimmed
  (blank is None); iban and bic also lose inner whitespace and are upper-cased, bank_code and foreign_account_number
  lose inner whitespace. Stub (PLAN 4.10) for banking.api.01's cash-account payee."""
  from api.invoices.payment_accounts import normalize_invoice_payment_account as impl

  return impl(account)


def has_usable_invoice_payment_account(account: Mapping[str, Any] | None, currency: str) -> bool:
  """src/lib/invoices/payment-accounts.ts hasUsableInvoicePaymentAccount: a foreign account needs an IBAN, or for
  USD/GBP bank_code + foreign_account_number + bic; SEK needs an IBAN, bankgiro, plusgiro, Swish or clearing +
  account number. Stub (PLAN 4.10) for banking.api.01's isUsableInvoicePayee."""
  from api.invoices.payment_accounts import has_usable_invoice_payment_account as impl

  return impl(account, currency)


def describe_missing_invoice_payment_account(currency: str) -> dict[str, str]:
  """{"sv", "en"}: what is missing for an invoice in `currency` (bankgiro/plusgiro/Swish for SEK, an IBAN account
  for a foreign currency)."""
  from api.invoices.payment_accounts import describe_missing_invoice_payment_account as impl

  return impl(currency)


# The numbering RPCs are ported (api.invoices.numbering, invoicing.api.01); re-exported for their callers.
from api.invoices.numbering import generate_delivery_note_number as generate_delivery_note_number
from api.invoices.numbering import peek_next_invoice_number as peek_next_invoice_number

# ── Branding constants, invoice font files, Peppol settings (for tenancy.api.01) ───────────────────────
# src/lib/invoices/branding-constants.ts is ported in api.invoices.pdf_parts; re-exported for the settings routes.
from api.invoices.pdf_parts import INVOICE_FONT_UPLOAD_MAX_BYTES as INVOICE_FONT_UPLOAD_MAX_BYTES
from api.invoices.pdf_parts import INVOICE_FONT_UPLOAD_MAX_MB as INVOICE_FONT_UPLOAD_MAX_MB
from api.invoices.pdf_parts import LOGO_UPLOAD_MAX_BYTES as LOGO_UPLOAD_MAX_BYTES
from api.invoices.pdf_parts import LOGO_UPLOAD_MAX_MB as LOGO_UPLOAD_MAX_MB

type InvoiceFontFileFormat = Literal["ttf", "woff"]


def detect_invoice_font_file_format(content: bytes) -> InvoiceFontFileFormat | None:
  """'ttf' or 'woff' by the file's signature, else None (src/lib/invoices/font-files.ts, ported early by
  invoicing.api.01)."""
  if len(content) < 4:
    return None
  if content[:4] == b"\x00\x01\x00\x00":
    return "ttf"
  signature = content[:4].decode("latin-1")
  if signature == "true":
    return "ttf"
  if signature == "wOFF":
    return "woff"
  return None


def get_invoice_font_content_type(file_format: InvoiceFontFileFormat) -> str:
  return "font/ttf" if file_format == "ttf" else "font/woff"


def to_invoice_font_data_url(content: bytes, file_format: InvoiceFontFileFormat) -> str:
  import base64

  return f"data:{get_invoice_font_content_type(file_format)};base64,{base64.b64encode(content).decode()}"


@dataclass(frozen=True, slots=True)
class PeppolOperationContext:
  """The `{ supabase, companyId, userId, log }` context of lib/invoices/peppol-settings-service.ts."""

  session: AsyncSession
  company_id: UUID
  user_id: UUID
  log: Any


@dataclass(frozen=True, slots=True)
class OperationOutcome:
  """lib/operations/types.ts OperationOutcome: ok with `data` (or a dry-run `preview`), or a failure carrying either
  a thrown `error` or a registry `code` with `details` and an optional Swedish message."""

  ok: bool
  data: Any = None
  created: bool = False
  dry_run: bool = False
  preview: Any = None
  code: str | None = None
  details: Any = None
  error: BaseException | None = None
  message_sv: str | None = None
  # With message_sv: another entry's answer under a code the door has published (PERIOD_LOCKED for a locked year).
  message_en: str | None = None
  remediation: Any = None
  warnings: list[dict[str, str]] | None = None
  # A failure after immutable verifikat were posted first (a batch's registrations and sales), by what each books.
  partial_posted_ids: dict[str, str] | None = None


def peppol_access_request_schema() -> Any:
  """PeppolAccessRequestSchema: the POST /settings/peppol/access body schema (ported by invoicing.api.10)."""
  from api.invoices import peppol_settings_service

  return peppol_settings_service.PeppolAccessRequestSchema


async def request_peppol_access_for_company(ctx: PeppolOperationContext, body: Any, *, requester_email: str | None) -> OperationOutcome:
  """The company asks for Peppol access: writes the request row and tells the operators by mail. Success data:
  {access, created} (ported by invoicing.api.10)."""
  from api.invoices import peppol_settings_service

  return await peppol_settings_service.request_peppol_access_for_company(ctx, body, requester_email=requester_email)


async def get_peppol_registration_status(ctx: PeppolOperationContext) -> OperationOutcome:
  """Receiving status for the company. Success data: {transport, receiving_supported, access, participant,
  registration (the full row or None)} (ported by invoicing.api.10)."""
  from api.invoices import peppol_settings_service

  return await peppol_settings_service.get_peppol_registration_status(ctx)


async def register_peppol_participant(ctx: PeppolOperationContext) -> OperationOutcome:
  """Publish the company's Peppol identifier for receiving. Success data: {registration}; a transport verdict fails
  with code PEPPOL_REGISTRATION_REJECTED | PEPPOL_REGISTRATION_FAILED and details {reason, code} (ported by
  invoicing.api.10)."""
  from api.invoices import peppol_settings_service

  return await peppol_settings_service.register_peppol_participant(ctx)


def is_stale_peppol_pending(row: Mapping[str, Any]) -> bool:
  """A pending registration row untouched for more than five minutes (ported by invoicing.api.09)."""
  return _peppol_registration.is_stale_peppol_pending(row)


def can_retry_peppol_registration(row: Mapping[str, Any]) -> bool:
  """Whether the row's stored error code is worth retrying (ported by invoicing.api.09)."""
  return _peppol_registration.can_retry_peppol_registration(row)


# deregisterCompanyFromPeppolReceiving's result: ok with the closed `registration`, or a failure `code` (a transport
# verdict, PEPPOL_REGISTRATION_REJECTED | PEPPOL_REGISTRATION_FAILED, carries `reason` and `detail`).
PeppolDeregistration = _peppol_registration.PeppolRegistrationResult


async def deregister_company_from_peppol_receiving(session: AsyncSession, company_id: UUID, transport: Any) -> PeppolDeregistration:
  """Withdraw the company's identifier from the Access Point and close its registration row (ported by
  invoicing.api.09)."""
  return await _peppol_registration.deregister_company_from_peppol_receiving(session, company_id, transport)


def resolve_peppol_transport() -> Any | None:
  """The configured Peppol transport (getPeppolTransportAvailability + getPeppolTransport), or None when no access
  point is switched on (ported early by invoicing.api.01)."""
  return _peppol_transport.resolve_peppol_transport()


def get_contrast_ratio(hex_fg: str, hex_bg: str) -> float:
  """The WCAG 2.x contrast ratio of two `#rrggbb` colors, in [1, 21] (argument order does not matter). Raises
  ValueError("Invalid hex color: <hex>") on anything else. Ported by invoicing.api.04 (api.invoices.contrast_check)."""
  return _contrast_check.get_contrast_ratio(hex_fg, hex_bg)


# ── Peppol transport and delivery records (needed by events.api.01, POST /webhooks/peppol/qvalia) ──────────────────

# src/lib/invoices/transports/qvalia.ts (ported early by invoicing.api.08 as api.invoices.transports.qvalia): the values
# events.api.01's webhook route reads from here. QVALIA_PROVIDER and QvaliaApiError are pinned by
# tests/parity/events/test_parity_events.py.
from api.invoices.transports.qvalia import QVALIA_PROVIDER as QVALIA_PROVIDER
from api.invoices.transports.qvalia import QvaliaApiError as QvaliaApiError
from api.invoices.transports.qvalia import create_qvalia_transport as create_qvalia_transport
from api.invoices.transports.qvalia import read_qvalia_config_from_env as read_qvalia_config_from_env


async def persist_verified_peppol_event(session: AsyncSession, *, company_id: UUID, event: Any, idempotency_key: str) -> None:
  """Record one verified provider event on its delivery (record_peppol_delivery_event), as the webhook route did with
  `{ ...event, idempotencyKey }` (ported by invoicing.api.09)."""
  await _peppol_delivery.persist_verified_peppol_event(session, company_id, dataclasses.replace(event, idempotency_key=idempotency_key))


async def persist_peppol_evidence(session: AsyncSession, *, company_id: UUID, idempotency_key: str, evidence: Any) -> None:
  """Record one evidence item on its delivery (record_peppol_delivery_evidence) (ported by invoicing.api.09)."""
  await _peppol_delivery.persist_peppol_evidence(session, company_id, idempotency_key, evidence)


# src/lib/invoices/matchable-statuses.ts (ported by invoicing.api.07; service re-exports for the banking and bookkeeping
# readers): a draft or cancelled invoice is no underlag, and the statuses a bank transaction can still be matched against.
from api.invoices.matchable_statuses import MATCHABLE_INVOICE_STATUSES as MATCHABLE_INVOICE_STATUSES
from api.invoices.matchable_statuses import MATCHABLE_SUPPLIER_INVOICE_STATUSES as MATCHABLE_SUPPLIER_INVOICE_STATUSES
from api.invoices.matchable_statuses import NON_ISSUED_INVOICE_STATUSES as NON_ISSUED_INVOICE_STATUSES

# src/lib/invoices/rot-rut-payout-matching.ts:OPEN_ROT_RUT_PAYOUT_STATUSES (ported by invoicing.api.11; re-exported for
# the transactions page reads, pinned by tests/parity/banking/test_parity_banking_owner_values.py).
from api.invoices.rot_rut_payout_matching import OPEN_ROT_RUT_PAYOUT_STATUSES as OPEN_ROT_RUT_PAYOUT_STATUSES


def escape_like_pattern(value: str) -> str:
  """src/lib/invoices/duplicate-payment-guard.ts escapeLikePattern: the needle truncated to MAX_LIKE_NEEDLE_LENGTH,
  with backslash, % and _ escaped so an ILIKE matches them literally."""
  from api.invoices.duplicate_payment_guard import escape_like_pattern as impl

  return impl(value)


def invoice_customer_share(invoice: Mapping[str, Any]) -> Any:
  """src/lib/invoices/customer-share.ts invoiceCustomerShare: the invoice total less the ROT/RUT deduction not yet
  reclaimed (signed like the total), öre-rounded; the total as stored when there is no deduction (ported early by
  invoicing.api.02)."""
  return _customer_share.invoice_customer_share(invoice)


def invoice_customer_outstanding(invoice: Mapping[str, Any], paid: Any) -> Any:
  """src/lib/invoices/customer-share.ts invoiceCustomerOutstanding: the customer's share of the invoice (total less
  the ROT/RUT deduction not yet reclaimed) less `paid`, öre-rounded (ported early by invoicing.api.02)."""
  return _customer_share.invoice_customer_outstanding(invoice, paid)


async def sync_rot_rut_reclaim_after_reversal(session: AsyncSession, company_id: Any, entry_id: Any) -> None:
  """src/lib/invoices/rot-rut-reclaim-reversal.ts syncRotRutReclaimAfterReversal: after a rot_rut_reclaim voucher is
  reversed, close the invoices it reopened and make the begäran reclaimable again. Ported by invoicing.api.11
  (api.invoices.rot_rut_reclaim_reversal)."""
  from api.invoices.rot_rut_reclaim_reversal import sync_rot_rut_reclaim_after_reversal as impl

  await impl(session, company_id, entry_id)


def build_batch_allocation_preview(input_: Mapping[str, Any]) -> dict[str, Any]:
  """lib/invoices/batch-allocation-preview.ts buildBatchAllocationPreview: the staged verifikat of a batch allocation
  (`{description, lines, ...}`). `input_` has the TS keys: transaction {amount, currency, date}, bankAccount,
  allocations, invoices (id -> {currency, remaining_amount, total}). One supplier invoice is described "Utbetalning
  leverantörsfaktura" (no number or name, GDPR Art. 25), two or more "Samlingsbetalning <date>". Ported by
  invoicing.api.03 (api.invoices.batch_allocation_preview)."""
  from api.invoices.batch_allocation_preview import build_batch_allocation_preview as impl

  return impl(input_)


# ── src/lib/invoices/duplicate-payment-guard.ts, duplicate-guard-currency.ts, ocr-keys.ts (ported early by invoicing.api.01),
# re-exported for banking.api.01's invoice-match suggestion; resolved on first call (import cycle).


def duplicate_amount_tolerance_pct() -> float:
  """DUPLICATE_AMOUNT_TOLERANCE_PCT: the ± fraction a payment and an invoice amount may differ by."""
  from api.invoices.duplicate_payment_guard import DUPLICATE_AMOUNT_TOLERANCE_PCT

  return DUPLICATE_AMOUNT_TOLERANCE_PCT


def duplicate_date_window_days() -> int:
  """DUPLICATE_DATE_WINDOW_DAYS: the ± days around the payment / invoice date."""
  from api.invoices.duplicate_payment_guard import DUPLICATE_DATE_WINDOW_DAYS

  return DUPLICATE_DATE_WINDOW_DAYS


def normalize_ocr_reference(value: str | None) -> str:
  """normalizeOcrReference: the reference's digits only ('' for none)."""
  from api.invoices.duplicate_payment_guard import normalize_ocr_reference as impl

  return impl(value)


def matches_normalized_reference(invoice_number: str | None, normalized_reference: str) -> bool:
  """ocr-keys.ts matchesNormalizedReference: whether a normalized bank reference equals the invoice number's bare
  digits or its printed OCR (Luhn check digit appended)."""
  from api.invoices.ocr_keys import matches_normalized_reference as impl

  return impl(invoice_number, normalized_reference)


def invoices_named_by_reference(invoices: Sequence[Mapping[str, Any]], normalized_reference: str) -> list[Mapping[str, Any]]:
  """ocr-keys.ts invoicesNamedByReference: the invoices an already digit-normalised bank reference names, in their order.

  Stub for banking.delta.09 (invoicing.delta.15 owns the port): reads only the two forms the ported ocr_keys knows (the bare
  number and the printed OCR, the first tier); Bankgirot's length-digit OCR, read when neither names an invoice, comes with
  the owner."""
  return [i for i in invoices if matches_normalized_reference(i.get("invoice_number"), normalized_reference)]


def normalize_currency_code(code: str | None) -> str:
  """duplicate-guard-currency.ts normalizeCurrencyCode: upper-cased, None/'' read as SEK."""
  from api.invoices.duplicate_guard_currency import normalize_currency_code as impl

  return impl(code)


def plan_amount_sweeps(reference: Mapping[str, Any], pct: float) -> dict[str, Any]:
  """duplicate-guard-currency.ts planAmountSweeps: `{sweeps: [{currency, low, high}], crossCurrencyUnverifiable}`
  for a ComparableAmount `{amount, currency, sek}`: the band in its own currency, plus a kronor band when it is
  foreign and has a SEK value. (The TS's `currencyFilter` is `currency` as a PostgREST or-filter: SEK matches NULL
  too.)"""
  from api.invoices.duplicate_guard_currency import plan_amount_sweeps as impl

  return impl(reference, pct)


def magnitudes_within_tolerance(reference: Mapping[str, Any], row: Mapping[str, Any], pct: float) -> bool:
  """duplicate-guard-currency.ts magnitudesWithinTolerance: same currency compares amounts, else both SEK values
  (False when either is None)."""
  from api.invoices.duplicate_guard_currency import magnitudes_within_tolerance as impl

  return impl(reference, row, pct)


def invoice_amount_sek(amount: Any, currency: str, total: Any = None, total_sek: Any = None, exchange_rate: Any = None) -> Any:
  """duplicate-guard-currency.ts invoiceAmountSek: an invoice amount in SEK from a stored conversion (total_sek
  pro-rated, else the rate), None when none establishes one."""
  from api.invoices.duplicate_guard_currency import invoice_amount_sek as impl

  return impl(amount, currency, total, total_sek, exchange_rate)


# ── Stubs for banking.api.02 (the /transactions routes) ──


async def detect_duplicate_payment_voucher(session: AsyncSession, args: Mapping[str, Any], opts: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
  """src/lib/invoices/duplicate-payment-detection.ts detectDuplicatePaymentVoucher: the posted, unlinked verifikat
  whose 19xx leg already books this bank row (`args` {companyId, transactionId, transactionDate, transactionAmount,
  transactionCurrency, transactionAmountSek, transactionExchangeRate}), as a DuplicateVoucherCandidate
  {journal_entry_id, voucher_label, entry_date, description, amount, bank_account_number, reason, amount_verified,
  unverified_reason}, or None. Ported by invoicing.api.05 (api.invoices.duplicate_payment_detection). The f55bc8614
  detector also reads args.cashAccountId and `opts` {skipClaimed}: invoicing.delta.14 brings both."""
  from api.invoices.duplicate_payment_detection import detect_duplicate_payment_voucher as impl

  return cast(dict[str, Any] | None, await impl(session, args))


async def detect_explaining_voucher_set_for_transaction(session: AsyncSession, company_id: Any, transaction: str | Mapping[str, Any]) -> dict[str, Any] | None:
  """src/lib/invoices/duplicate-payment-detection.ts detectExplainingVoucherSetForTransaction: the set of posted
  unlinked vouchers whose bank legs add up exactly to the row (an id, or the row {id, date, amount, currency,
  amount_sek, exchange_rate, cash_account_id, journal_entry_id}), as an ExplainingVoucherSet {vouchers, total,
  bank_account_number, same_date}, or None. Ported by invoicing.api.05 (api.invoices.duplicate_payment_detection)."""
  from api.invoices.duplicate_payment_detection import detect_explaining_voucher_set_for_transaction as impl

  return cast(dict[str, Any] | None, await impl(session, company_id, transaction))


async def get_best_invoice_match(session: AsyncSession, company_id: Any, transaction: Mapping[str, Any], min_confidence: float = 0.80) -> dict[str, Any] | None:
  """src/lib/invoices/invoice-matching.ts getBestInvoiceMatch: the best open customer invoice for an income row
  ({invoice, confidence, matchReason}) when its confidence reaches `min_confidence`, else None. Ported by
  invoicing.api.06 (api.invoices.invoice_matching)."""
  from api.invoices.invoice_matching import get_best_invoice_match as impl

  return cast(dict[str, Any] | None, await impl(session, company_id, transaction, min_confidence))


async def load_open_rot_rut_payout_requests(session: AsyncSession, company_id: Any) -> list[dict[str, Any]]:
  """src/lib/invoices/rot-rut-payout-candidates.ts loadOpenRotRutPayoutRequests: the company's open, unsettled ROT/RUT
  payout requests {id, name, deduction_type, status, requested_total, decided_total, settlement_journal_entry_id};
  [] on a read error. Ported by invoicing.api.11 (api.invoices.rot_rut_payout_candidates)."""
  from api.invoices.rot_rut_payout_candidates import load_open_rot_rut_payout_requests as impl

  return await impl(session, company_id)


def find_rot_rut_payout_match(transaction: Mapping[str, Any], open_requests: list[dict[str, Any]]) -> dict[str, Any] | None:
  """src/lib/invoices/rot-rut-payout-matching.ts findRotRutPayoutMatch: the one open begäran whose expected payout
  equals a SEK income row ({request, confidence, matchMethod}), or None. Ported by invoicing.api.11
  (api.invoices.rot_rut_payout_matching)."""
  from api.invoices.rot_rut_payout_matching import find_rot_rut_payout_match as impl

  return impl(transaction, open_requests)


def find_rot_rut_payout_set_match(
  transaction: Mapping[str, Any], open_requests: list[dict[str, Any]], options: Mapping[str, Any] | None = None
) -> dict[str, Any] | None:
  """src/lib/invoices/rot-rut-payout-set-matching.ts findRotRutPayoutSetMatch: the exact covering set of open begäran
  whose expected payouts add up to a SEK income row Skatteverket paid as one transfer ({requests, confidence,
  matchMethod, total}), or None. Ported by invoicing.api.11 (api.invoices.rot_rut_payout_set_matching)."""
  from api.invoices.rot_rut_payout_set_matching import find_rot_rut_payout_set_match as impl

  return impl(transaction, open_requests, options)


async def record_invoice_payment_row(session: AsyncSession, params: Mapping[str, Any]) -> dict[str, Any]:
  """src/lib/invoices/invoice-payment-row.ts recordInvoicePaymentRow: insert the invoice_payments row for a payment
  ({userId, companyId, invoice {id, currency, exchange_rate, paid_amount}, paymentDate, newPaidAmount,
  journalEntryId, transactionId?, exchangeRate?, notes?}; amount = newPaidAmount minus the prior paid_amount, öre
  rounded); {ok: true, id} or {ok: false, error, code?} (code the SQLSTATE, e.g. 23505). Stub (PLAN 4.10) for
  banking.api.02 (link-journal-entry, match-invoice)."""
  from api.invoices.invoice_payment_row import record_invoice_payment_row as impl

  return await impl(session, params)


async def match_transaction_to_rot_rut_payout(session: AsyncSession, user_id: Any, company_id: Any, params: Mapping[str, Any], log: Any) -> dict[str, Any]:
  """src/lib/invoices/rot-rut-match-transaction.ts matchTransactionToRotRutPayout: settle the ROT/RUT begäran
  `params.requestIds` (one, or a Skatteverket bundle) from an income SEK bank row `params.transactionId`, linking the
  row to the one voucher (Debit the row's 19xx, Credit 1513 per begäran). {ok: true, journalEntryId, amount,
  fullyPaid, requests, request?} | {ok: false, kind: 'code', code, details?} | {ok: false, kind: 'error', error,
  stage: 'fetch' | 'book' | 'update', journalEntryId?}. Ported by invoicing.api.11
  (api.invoices.rot_rut_match_transaction)."""
  from api.invoices.rot_rut_match_transaction import match_transaction_to_rot_rut_payout as impl

  return await impl(session, user_id, company_id, params, log)


def plan_invoice_payment(invoice: Mapping[str, Any], payment_amount_in_invoice_currency: Any, opts: Mapping[str, Any] | None = None) -> dict[str, Any]:
  """src/lib/invoices/apply-invoice-payment.ts planInvoicePayment: the overshoot guard and paid/remaining math of one
  payment against an invoice ({total, paid_amount?, remaining_amount?}), with `opts.absorbOreRounding` letting a
  pure-SEK whole-krona payment settle a sub-krona remainder in full. {ok: true, plan: {newPaidAmount, newRemaining,
  isFullyPaid, newStatus, oreSettled}} or {ok: false, code: 'MATCH_AMOUNT_EXCEEDS_REMAINING', details:
  {transaction_amount, remaining_amount, excess}}. Stub (PLAN 4.10) for banking.api.02 (match-invoice)."""
  from api.invoices.apply_invoice_payment import plan_invoice_payment as impl

  return impl(invoice, payment_amount_in_invoice_currency, opts)


def plan_supplier_bank_match(args: Mapping[str, Any]) -> dict[str, Any]:
  """src/lib/invoices/apply-supplier-payment.ts planSupplierBankMatch: the whole payment plan of matching one bank row
  (`args.transaction` {amount (negative), currency, amount_sek?}) to one supplier invoice (`args.invoice` {total,
  paid_amount?, remaining_amount?, currency, exchange_rate?, registration_journal_entry_id?}) under
  `args.accountingMethod`: the 6570 bank fee split, the overshoot guard, öresavrundning (3740), the SEK and
  kursdifferens resolution and the kontantmetoden refusals. {ok: true, plan: {newPaidAmount, newRemaining, isFullyPaid,
  newStatus, oreSettled, settledAmount, bankFeeSek, booking}} (booking {kind: 'cash', settledBankSek?, bankFeeSek} |
  {kind: 'clearing', paymentAmount, exchangeRateDifference?, sekClearingDebt?, bankFeeSek}) or {ok: false, code:
  'MATCH_SI_AMOUNT_EXCEEDS_REMAINING' | 'SI_FX_RATE_MISSING' | 'MATCH_SI_CASH_FX_UNSUPPORTED' |
  'SI_CASH_PARTIAL_UNSUPPORTED', details}. Ported by invoicing.api.03 (api.invoices.apply_supplier_payment)."""
  from api.invoices.apply_supplier_payment import plan_supplier_bank_match as impl

  return impl(args)


async def book_customer_bank_match(ctx: Any, args: Mapping[str, Any]) -> dict[str, Any]:
  """src/lib/invoices/book-customer-bank-match.ts bookCustomerBankMatch: book one bank row as the payment of a customer
  invoice, the one path of the session route, the v1 route and the approval of a staged match. Ported early by
  banking.delta.02 (api.invoices.book_customer_bank_match)."""
  from api.invoices.book_customer_bank_match import book_customer_bank_match as impl

  return await impl(ctx, args)


async def book_supplier_bank_match(session: AsyncSession, args: Mapping[str, Any]) -> dict[str, Any]:
  """src/lib/invoices/book-supplier-bank-match.ts bookSupplierBankMatch: book one bank row as the payment of a supplier
  invoice, the one path of every door and of the debit of a signed payment order. Ported early by banking.delta.03
  (api.invoices.book_supplier_bank_match)."""
  from api.invoices.book_supplier_bank_match import book_supplier_bank_match as impl

  return await impl(session, args)


async def guard_already_explained(
  session: AsyncSession, company_id: Any, transaction: str | Mapping[str, Any], override: Mapping[str, Any], options: Mapping[str, Any] | None = None
) -> dict[str, Any]:
  """src/lib/invoices/already-explained-guard.ts guardAlreadyExplained, ported by invoicing.api.02."""
  from api.invoices.already_explained_guard import guard_already_explained as impl

  return await impl(session, company_id, transaction, override, options)


def already_explained_details(outcome: Mapping[str, Any]) -> dict[str, Any]:
  """src/lib/invoices/already-explained-guard.ts alreadyExplainedDetails, ported by invoicing.api.02."""
  from api.invoices.already_explained_guard import already_explained_details as impl

  return impl(outcome)


async def record_explained_override(
  session: AsyncSession, company_id: Any, transaction_id: str, explaining_set: Mapping[str, Any], audit: Mapping[str, Any], on_error: Any = None
) -> None:
  """src/lib/invoices/already-explained-guard.ts recordExplainedOverride, ported by invoicing.api.02."""
  from api.invoices.already_explained_guard import record_explained_override as impl

  await impl(session, company_id, transaction_id, explaining_set, audit, on_error)


async def plan_batch_cash_lines(
  session: AsyncSession, company_id: Any, transaction_id: Any, allocations: list[dict[str, Any]], unbooked: list[dict[str, Any]]
) -> dict[str, Any]:
  """lib/invoices/batch-cash-method-guard.ts planBatchCashLines: kontantmetoden in a samlingsbetalning (crm#1539), each
  unbooked customer invoice's sale and moms lines for match_batch_allocate's cash_lines: {ok: True, cashLines: {invoice id:
  [{account_number, debit_amount, credit_amount, line_description?, dimensions?}]}}, {ok: False, unsupported,
  invoiceId?} for what that entry cannot carry, or {ok: False, error}. The refusals read off the arguments alone answer
  here; the plan itself waits for invoicing.delta.13."""
  if any(u["kind"] == "supplier_invoice" for u in unbooked):
    return {"ok": False, "unsupported": "supplier_invoice"}
  unbooked_ids = {str(u["id"]) for u in unbooked}
  for a in allocations:
    if a["kind"] != "customer_invoice":
      return {"ok": False, "unsupported": "supplier_invoice"}
    if not a.get("invoice_id") or str(a["invoice_id"]) not in unbooked_ids:
      return {"ok": False, "unsupported": "mixed_with_booked", "invoiceId": a.get("invoice_id")}
  raise PortStub("src/lib/invoices/batch-cash-method-guard.ts:planBatchCashLines")


async def find_cash_method_unbooked_allocations(session: AsyncSession, company_id: Any, allocations: list[dict[str, Any]]) -> dict[str, Any]:
  """src/lib/invoices/batch-cash-method-guard.ts findCashMethodUnbookedAllocations: under kontantmetoden, the
  allocations whose invoice has no booking yet (clearing it off 1510/2440 would never book its revenue/cost and moms):
  {ok: true, unbooked: [{kind, id, invoice_number}]} or {ok: false, error} on a lookup failure. Ported by
  invoicing.api.03 (api.invoices.batch_cash_method_guard)."""
  from api.invoices.batch_cash_method_guard import find_cash_method_unbooked_allocations as impl

  return await impl(session, company_id, allocations)


async def clear_settled_batch_allocation_suggestions(session: AsyncSession, company_id: Any, allocations: list[Mapping[str, Any]], transaction_id: str) -> None:
  """src/lib/invoices/clear-settled-batch-allocations.ts clearSettledBatchAllocationSuggestions: for every allocation
  the batch settled in full (status 'paid'), clearSettledInvoiceSuggestions on its invoice ('invoice' or
  'supplier_invoice') except the source transaction. Best effort. Ported by invoicing.api.04 (api.invoices.clear_settled)."""
  await _clear_settled.clear_settled_batch_allocation_suggestions(session, company_id, allocations, transaction_id)


async def detect_explaining_voucher_sets(session: AsyncSession, args: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
  """src/lib/invoices/duplicate-payment-detection.ts detectExplainingVoucherSets: per bank transaction id, the one set
  (up to EXPLAINING_SET_MAX_VOUCHERS) of unlinked posted verifikat whose bank legs sum exactly to it, as
  ExplainingVoucherSet `{vouchers: [{journal_entry_id, voucher_label, voucher_series, voucher_number, entry_date,
  description, source_type, amount, bank_account_number}], total, bank_account_number, same_date}`. `args`:
  {companyId, bankAccountNumber, transactions: [{id, date, amount, currency}]}. Ported by invoicing.api.05
  (api.invoices.duplicate_payment_detection)."""
  from api.invoices.duplicate_payment_detection import detect_explaining_voucher_sets as impl

  return cast(dict[str, dict[str, Any]], await impl(session, args))


async def process_overdue_reminders() -> dict[str, Any]:
  """src/lib/invoices/reminder-processor.ts processOverdueReminders: send the due reminder level of every overdue
  invoice of every company with reminders on, book the påminnelseavgift and record the reminder row; the run summary
  {processed, sent, failed, results: [{invoiceId, invoiceNumber, customerEmail, reminderLevel, success, error?}]}.
  Ported by invoicing.api.11 (api.invoices.reminder_processor); the reminder job reaches it only once
  REMINDERS_SENDING_ENABLED is turned on."""
  from api.invoices.reminder_processor import process_overdue_reminders as impl

  return dict(await impl())


async def sync_draft_vat_headers_for_customer(session: AsyncSession, company_id: UUID | str, customer_id: UUID | str) -> int:
  """Re-derive the VAT header of the customer's open drafts after a customer write. Best effort: answers the number
  of drafts updated and never raises. Ported by invoicing.api.13 (api.invoices.sync_draft_vat_headers)."""
  from api.invoices.sync_draft_vat_headers import sync_draft_vat_headers_for_customer as impl

  return await impl(session, company_id, customer_id)


# ── Ported (invoicing.api.01). The modules import the engine and other services that import this one, so the
# re-exports resolve on first call rather than at import. ──


def paid_at_from_date(payment_date: str) -> str:
  from api.invoices.paid_events import paid_at_from_date as impl

  return impl(payment_date)


async def emit_invoice_paid_if_settled(session: AsyncSession, params: Mapping[str, Any]) -> str:
  from api.invoices.paid_events import emit_invoice_paid_if_settled as impl

  return await impl(session, params)


async def emit_supplier_invoice_paid_if_settled(session: AsyncSession, params: Mapping[str, Any]) -> str:
  from api.invoices.paid_events import emit_supplier_invoice_paid_if_settled as impl

  return await impl(session, params)


async def clear_settled_invoice_suggestions(
  session: AsyncSession, company_id: Any, kind: str, invoice_id: Any, options: Mapping[str, Any] | None = None
) -> None:
  from api.invoices.clear_settled import clear_settled_invoice_suggestions as impl

  await impl(session, company_id, kind, invoice_id, options)


async def link_invoice_to_voucher(
  session: AsyncSession,
  invoice_id: UUID | str,
  journal_entry_id: UUID | str,
  user_id: UUID | str | None,
  company_id: UUID | str,
  notes: str | None = None,
) -> dict[str, Any]:
  """The `link_invoice_to_voucher` RPC (api.invoices.voucher_matching.link_invoice_to_voucher_rpc)."""
  from api.invoices.voucher_matching import link_invoice_to_voucher_rpc

  return await link_invoice_to_voucher_rpc(session, invoice_id, journal_entry_id, user_id, company_id, notes)


def get_vat_treatment_for_rate(rate: float) -> str:
  """src/lib/invoices/vat-rules.ts getVatTreatmentForRate (api.invoices.vat_rules)."""
  from api.invoices.vat_rules import get_vat_treatment_for_rate as impl

  return impl(rate)


def compute_line_net(quantity: float, unit_price: float, discount_percent: float | None = None) -> float:
  """src/lib/invoices/line-amounts.ts computeLineNet (api.invoices.line_amounts)."""
  from api.invoices.line_amounts import compute_line_net as impl

  return impl(quantity, unit_price, discount_percent)


def compute_deduction(item: Mapping[str, Any]) -> float:
  """src/lib/invoices/rot-rut-rules.ts computeDeduction (api.invoices.rot_rut_rules)."""
  from api.invoices.rot_rut_rules import compute_deduction as impl

  return impl(item)


def compute_line_deductions(items: Sequence[Mapping[str, Any]], currency: str | None) -> list[float]:
  """src/lib/bookkeeping/rot-rut-rules.ts computeLineDeductions (api.invoices.rot_rut_rules)."""
  from api.invoices.rot_rut_rules import compute_line_deductions as impl

  return impl(items, currency)


def deduction_line_issues(items: list[Any]) -> list[DeductionLineIssue]:
  """src/lib/invoices/rot-rut-rules.ts deductionLineIssues (api.invoices.rot_rut_rules)."""
  from api.invoices.rot_rut_rules import deduction_line_issues as impl

  return impl(items)


def normalize_housework_type(value: str | None) -> str | None:
  """src/lib/invoices/rot-rut-rules.ts normalizeHouseworkType (api.invoices.rot_rut_rules)."""
  from api.invoices.rot_rut_rules import normalize_housework_type as impl

  return impl(value)


# Purchasing's call surface over the invoicing ports (supplier-voucher-matching.ts, supplier-settlement-side.ts,
# duplicate-payment-candidates.ts, duplicate-guard-history.ts), in the TS argument and result shapes its routes use.


async def resolve_supplier_settlement_side(session: AsyncSession, company_id: Any, supplier_invoice_id: str) -> dict[str, str]:
  """src/lib/invoices/supplier-settlement-side.ts resolveSupplierSettlementSide as `{side, accountPrefix, entrySide}`
  (api.invoices.supplier_settlement_side)."""
  from api.invoices.supplier_settlement_side import resolve_supplier_settlement_side as impl

  side = await impl(session, company_id, supplier_invoice_id)
  return {"side": side.side, "accountPrefix": side.account_prefix, "entrySide": side.entry_side}


async def find_matching_vouchers_for_supplier_invoice(
  session: AsyncSession, company_id: Any, invoice: Mapping[str, Any], options: Mapping[str, Any] | None = None
) -> list[dict[str, Any]]:
  """src/lib/invoices/supplier-voucher-matching.ts findMatchingVouchersForSupplierInvoice, `options` {limit?,
  dateWindowDays?, settlementSide?, includeShared?, voucher?} (api.invoices.supplier_voucher_matching). The matcher is at
  the previous pin: it offers no shared voucher (includeShared) and cannot look one up by its number."""
  from api.invoices.supplier_settlement_side import SupplierSettlementSide
  from api.invoices.supplier_voucher_matching import find_matching_vouchers_for_supplier_invoice as impl

  opts = options or {}
  if opts.get("voucher") is not None:
    # A search for one verifikat must never answer the suggestions instead (invoicing's delta of the matcher ports it).
    raise PortStub("src/lib/invoices/supplier-voucher-matching.ts:findMatchingVouchersForSupplierInvoice voucher")
  side = opts.get("settlementSide")
  settlement_side = SupplierSettlementSide(side=side["side"], account_prefix=side["accountPrefix"], entry_side=side["entrySide"]) if side is not None else None
  kwargs: dict[str, Any] = {"date_window_days": opts.get("dateWindowDays"), "settlement_side": settlement_side}
  if opts.get("limit") is not None:
    kwargs["limit"] = opts["limit"]
  return [dict(c) for c in await impl(session, company_id, invoice, **kwargs)]


async def link_supplier_invoice_to_voucher(session: AsyncSession, user_id: Any, company_id: Any, params: Mapping[str, Any]) -> dict[str, Any]:
  """src/lib/invoices/supplier-voucher-matching.ts linkSupplierInvoiceToVoucher, `params` {supplierInvoiceId,
  journalEntryId, notes?}: `{ok: True, result}` or `{ok: False, code, details}` (api.invoices.supplier_voucher_matching)."""
  from api.invoices.supplier_voucher_matching import link_supplier_invoice_to_voucher as impl

  if params.get("amount") is not None:
    # A stated share must never link the whole remainder instead (invoicing.delta.12 ports it).
    raise PortStub("src/lib/invoices/supplier-voucher-matching.ts:linkSupplierInvoiceToVoucher amount")
  outcome = await impl(
    session,
    user_id,
    company_id,
    supplier_invoice_id=params["supplierInvoiceId"],
    journal_entry_id=params["journalEntryId"],
    notes=params.get("notes"),
  )
  if outcome.ok:
    return {"ok": True, "result": outcome.result}
  return {"ok": False, "code": outcome.code, "details": outcome.details}


async def find_duplicate_payment_candidates_for_supplier_invoice(session: AsyncSession, params: Mapping[str, Any]) -> list[dict[str, Any]]:
  """src/lib/invoices/duplicate-payment-candidates.ts findDuplicatePaymentCandidatesForSupplierInvoice, `params`
  {companyId, invoice, paymentAmount, paymentDate} (api.invoices.duplicate_payment_candidates)."""
  from api.invoices.duplicate_payment_candidates import find_duplicate_payment_candidates_for_supplier_invoice as impl

  candidates = await impl(
    session, company_id=params["companyId"], invoice=params["invoice"], payment_amount=params["paymentAmount"], payment_date=params["paymentDate"]
  )
  return [dict(c) for c in candidates]


async def record_supplier_invoice_duplicate_guard_bypass(session: AsyncSession, input_: Mapping[str, Any]) -> None:
  """src/lib/invoices/duplicate-guard-history.ts recordSupplierInvoiceDuplicateGuardBypass, `input_` {companyId,
  invoice, paymentAmount, paymentDate, paymentAccount, journalEntryId, actor} (api.invoices.duplicate_guard_history).
  Never raises."""
  from api.invoices.duplicate_guard_history import record_supplier_invoice_duplicate_guard_bypass as impl

  await impl(
    session,
    company_id=input_["companyId"],
    invoice=input_["invoice"],
    payment_amount=input_["paymentAmount"],
    payment_date=input_["paymentDate"],
    journal_entry_id=input_["journalEntryId"],
    actor=input_["actor"],
    payment_account=input_.get("paymentAccount"),
  )


def beslut_file_is_for_company(beslut: Any, company_org_number: str | None) -> bool:
  """src/lib/invoices/rot-rut-beslut-file.ts beslutFileIsForCompany: whether a ROT/RUT beslutsfil's utförare is this
  company, whichever form either side writes the number in. Stub (tests only: platform.delta.07's org-number-doors test)."""
  raise PortStub("src/lib/invoices/rot-rut-beslut-file.ts:beslutFileIsForCompany")


async def withdraw_pending_reminder_batches(session: AsyncSession, company_id: UUID | str, now: Any) -> int:
  """src/lib/reminders/withdraw.ts withdrawPendingReminderBatches: reject the company's pending reminder_daily_batch
  operations as superseded (reminders turned off); the number withdrawn, raising on a failed write. Stub (PLAN 4.10)
  for tenancy.delta.02 (PUT /settings)."""
  from api.common.port_stub import PortStub

  raise PortStub("src/lib/reminders/withdraw.ts:withdrawPendingReminderBatches")


async def vat_invoice_deferral_shares(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  """The `vat_invoice_deferral_shares(p_company_id)` RPC (db_objects: invoicing, python_service): the verifikat whose
  interim lines the momsdeklaration reads as the sale a customer invoice deferred (29xx) or accrued (17xx) with moms
  (crm#1919), one row per verifikat and revenue account: `journal_entry_id` (UUID), `target_account`, `share` (the part of
  its 29xx lines) and `accrued_share` (of its 17xx lines), both Decimal to 12 decimals. Stub (PLAN 4.10) for vat.tests.01
  (get_vat_declaration_totals)."""
  from api.common.port_stub import PortStub

  raise PortStub("function:vat_invoice_deferral_shares")


async def get_payout_recognition(session: AsyncSession, company_id: Any, request: Mapping[str, Any], paid_amount: Any, payment_date: str) -> dict[str, Any]:
  """src/lib/invoices/rot-rut-payout-recognition.ts getPayoutRecognition: under kontantmetoden, the part of a rot/rut payout paid on
  invoices whose deduction share was never booked: {ok: True, recognition: {amount, lines, invoices} | None}, {ok: False, code, details}
  when Skatteverket's split per invoice is unknown, or {ok: False, error}. Stub (PLAN 4.10) for skatteverket.api.02 (a set-off on the
  skattekonto)."""
  from api.common.port_stub import PortStub

  raise PortStub("src/lib/invoices/rot-rut-payout-recognition.ts:getPayoutRecognition")


async def attach_rot_rut_payout_voucher(session: AsyncSession, company_id: Any, request_id: str, journal_entry_id: str, amount: Any) -> dict[str, Any]:
  """src/lib/invoices/rot-rut-settle.ts attachRotRutPayoutVoucher: settle a begäran with a payout verifikat booked outside the settle flow
  (a set-off on the skattekonto): {ok: True, request, fullyPaid}, {ok: False, kind: 'code', code} or {ok: False, kind: 'error', error}.
  Stub (PLAN 4.10) for skatteverket.api.02."""
  from api.common.port_stub import PortStub

  raise PortStub("src/lib/invoices/rot-rut-settle.ts:attachRotRutPayoutVoucher")
