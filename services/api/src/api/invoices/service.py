"""Invoice services. Stubs for the parts other modules need before invoicing is ported (PLAN 4.10).

The constants are stubs too: their values are copied verbatim from the TS so that request schemas built on them
(lib/api/schemas.ts) import; the invoicing executor replaces them with the real port and closes the stub rows.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, get_args
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

# src/lib/invoices/email-recipients.ts:MAX_INVOICE_EMAIL_COPY_RECIPIENTS (stub: MAX_INVOICE_EMAIL_RECIPIENTS - 1)
MAX_INVOICE_EMAIL_COPY_RECIPIENTS = 20 - 1

# src/lib/invoices/posting-account.ts:INVOICE_POSTING_ACCOUNT_REGEX (stub: JS source copied verbatim)
INVOICE_POSTING_ACCOUNT_REGEX = r"^[123]\d{3}$"

# src/lib/invoices/invoice-vat-override.ts:INVOICE_VAT_TREATMENT_OVERRIDES (stub: value copied verbatim)
type InvoiceVatTreatmentOverride = Literal["standard", "export", "reverse_charge"]
INVOICE_VAT_TREATMENT_OVERRIDES: tuple[InvoiceVatTreatmentOverride, ...] = get_args(InvoiceVatTreatmentOverride.__value__)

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

# src/lib/invoices/payment-accounts.ts:NON_IBAN_CURRENCIES (stub: value copied verbatim)
NON_IBAN_CURRENCIES = ("USD", "GBP")

# src/lib/invoices/recurring-placeholders.ts:PERIOD_PLACEHOLDER_REQUIRES_START_MESSAGE (stub: value copied verbatim)
PERIOD_PLACEHOLDER_REQUIRES_START_MESSAGE = "Ange Periodstart för att kunna använda {periodstart}, {periodslut} och {nästa periodstart}."


@dataclass(frozen=True, slots=True)
class DeductionLineIssue:
  index: int
  field: Literal["work_type", "labor_hours", "deduction_type"]
  code: str


def get_vat_treatment_for_rate(rate: float) -> str:
  """src/lib/invoices/vat-rules.ts getVatTreatmentForRate: 25 → standard_25, 12 → reduced_12, 6 → reduced_6, 0 →
  exempt, anything else standard_25. Stub (PLAN 4.10) for bookkeeping.api.02's accruals_from_invoices."""
  raise PortStub("src/lib/invoices/vat-rules.ts:getVatTreatmentForRate")


def compute_deduction(item: Mapping[str, Any]) -> float:
  """src/lib/invoices/rot-rut-rules.ts computeDeduction: one item's ROT/RUT/grön teknik deduction in invoice currency
  (the kind's percent of the net line incl. VAT, capped at it, öre-rounded; 0 without a deduction or a known rate).
  Stub (PLAN 4.10) for bookkeeping.api.06's invoice line builders."""
  raise PortStub("src/lib/invoices/rot-rut-rules.ts:computeDeduction")


def find_supplier_invoice_match(transaction: Mapping[str, Any], unpaid_invoices: list[Mapping[str, Any]]) -> dict[str, Any] | None:
  """src/lib/invoices/supplier-invoice-matching.ts findSupplierInvoiceMatch: the best supplier invoice for an expense
  transaction ({supplierInvoice, confidence, matchMethod, ambiguous?}) or None. Stub (PLAN 4.10) for
  bookkeeping.api.06's supplier-invoice retro-match handler."""
  raise PortStub("src/lib/invoices/supplier-invoice-matching.ts:findSupplierInvoiceMatch")


async def log_match_event(session: AsyncSession, user_id: Any, transaction_id: Any, action: str, opts: Mapping[str, Any] | None = None) -> None:
  """src/lib/invoices/match-log.ts logMatchEvent: append a payment_match_log row; never raises. Stub (PLAN 4.10) for
  bookkeeping.api.06's supplier-invoice retro-match handler."""
  raise PortStub("src/lib/invoices/match-log.ts:logMatchEvent")


def to_single_line(text: str | None) -> str:
  """src/lib/invoices/display.ts toSingleLine: whitespace runs (line breaks included) collapsed to one space, trimmed.
  Stub (PLAN 4.10) for bookkeeping.api.02's accruals_from_invoices."""
  raise PortStub("src/lib/invoices/display.ts:toSingleLine")


def compute_line_net(quantity: float, unit_price: float, discount_percent: float | None = None) -> float:
  raise PortStub("src/lib/invoices/line-amounts.ts:computeLineNet")


def deduction_line_issues(items: list[Any]) -> list[DeductionLineIssue]:
  raise PortStub("src/lib/invoices/rot-rut-rules.ts:deductionLineIssues")


def normalize_housework_type(value: str | None) -> str | None:
  raise PortStub("src/lib/invoices/rot-rut-rules.ts:normalizeHouseworkType")


def mentions_period_placeholder(texts: list[str | None]) -> bool:
  raise PortStub("src/lib/invoices/recurring-placeholders.ts:mentionsPeriodPlaceholder")


def parse_custom_issuance_lines(raw_body: Any) -> dict[str, Any]:
  """The user-edited issuance lines of mark-sent/send: {ok: true, lines} or {ok: false, error, details}."""
  raise PortStub("src/lib/invoices/issuance-custom-lines.ts:parseCustomIssuanceLines")


def get_display_total(invoice: Mapping[str, Any], company: Mapping[str, Any] | None) -> dict[str, Any]:
  """src/lib/invoices/rounding.ts getDisplayTotal: {displayed, rounding_delta, applies}. Rounding is enabled by
  `invoice.ore_rounding ?? company.ore_rounding ?? True`; it applies to SEK only, when the total has öre: displayed is
  the total rounded half away from zero, rounding_delta `Math.round((displayed - total) * 100) / 100`. Otherwise the
  total itself with delta 0. Stub (PLAN 4.10) for bookkeeping.api.06's early port of proposePaymentLines."""
  raise PortStub("src/lib/invoices/rounding.ts:getDisplayTotal")


@dataclass(frozen=True, slots=True)
class AmountToPay:
  """rounding.ts AmountToPay: the öre-rounded display total, whether a ROT/RUT deduction applies, and what the
  customer owes (`to_pay`)."""

  rounding: Any
  deduction_applies: bool
  to_pay: Any


def get_amount_to_pay(invoice: Mapping[str, Any], company: Mapping[str, Any] | None) -> AmountToPay:
  """The amount the customer is asked to pay: getDisplayTotal, then minus the ROT/RUT deduction (fakturamodellen)."""
  raise PortStub("src/lib/invoices/rounding.ts:getAmountToPay")


def company_with_invoice_payment_account(company: Mapping[str, Any], currency: str | None, payment_details: Any) -> Mapping[str, Any]:
  """The company settings with the payment-account fields of the invoice's currency (a EUR invoice never prints the
  SEK account)."""
  raise PortStub("src/lib/invoices/payment-accounts.ts:companyWithInvoicePaymentAccount")


def customer_greeting_name(customer: Mapping[str, Any]) -> str:
  """The name a customer mail greets ("Hej Erik,"): a person's first name, a business's name, or ""."""
  raise PortStub("src/lib/invoices/customer-greeting-name.ts:customerGreetingName")


@dataclass(frozen=True, slots=True)
class InvoicePaymentRow:
  """payment-rows.ts InvoicePaymentRow; `emphasis` marks the reference the customer copies into the bank."""

  key: str
  label: str
  value: str
  emphasis: bool | None = None


def build_invoice_payment_rows(*, company: Mapping[str, Any], invoice: Mapping[str, Any], lang: Literal["sv", "en"]) -> list[InvoicePaymentRow]:
  """The PDF payment box's rows (same order, budget and labels), shared with the invoice and reminder mails."""
  raise PortStub("src/lib/invoices/payment-rows.ts:buildInvoicePaymentRows")


def is_invoice_payment_account_currency(value: Any) -> bool:
  """Whether `value` is a currency an invoice payment account can be held in (INVOICE_PAYMENT_ACCOUNT_CURRENCIES)."""
  raise PortStub("src/lib/invoices/payment-accounts.ts:isInvoicePaymentAccountCurrency")


def normalize_invoice_payment_account(account: Mapping[str, Any]) -> dict[str, str | None]:
  """src/lib/invoices/payment-accounts.ts normalizeInvoicePaymentAccount: the ten InvoicePaymentAccount keys trimmed
  (blank is None); iban and bic also lose inner whitespace and are upper-cased, bank_code and foreign_account_number
  lose inner whitespace. Stub (PLAN 4.10) for banking.api.01's cash-account payee."""
  raise PortStub("src/lib/invoices/payment-accounts.ts:normalizeInvoicePaymentAccount")


def has_usable_invoice_payment_account(account: Mapping[str, Any] | None, currency: str) -> bool:
  """src/lib/invoices/payment-accounts.ts hasUsableInvoicePaymentAccount: a foreign account needs an IBAN, or for
  USD/GBP bank_code + foreign_account_number + bic; SEK needs an IBAN, bankgiro, plusgiro, Swish or clearing +
  account number. Stub (PLAN 4.10) for banking.api.01's isUsableInvoicePayee."""
  raise PortStub("src/lib/invoices/payment-accounts.ts:hasUsableInvoicePaymentAccount")


def describe_missing_invoice_payment_account(currency: str) -> dict[str, str]:
  """{"sv", "en"}: what is missing for an invoice in `currency` (bankgiro/plusgiro/Swish for SEK, an IBAN account
  for a foreign currency)."""
  raise PortStub("src/lib/invoices/payment-accounts.ts:describeMissingInvoicePaymentAccount")


async def peek_next_invoice_number(session: AsyncSession, company_id: UUID, document_type: str = "invoice") -> str:
  """The `peek_next_invoice_number(p_company_id, p_document_type)` RPC (db_objects: invoicing, python_service; called by
  src/app/api/invoices/next-number/route.ts): previews the next invoice number without consuming it ('F001' for a
  fresh company with prefix F). A caller with a user in its context must be a member of the company (42501)."""
  raise PortStub("function:peek_next_invoice_number")


async def generate_delivery_note_number(session: AsyncSession, company_id: UUID) -> str:
  """The `generate_delivery_note_number(p_company_id)` RPC (db_objects: invoicing, python_service; called by
  src/app/api/invoices/route.ts): allocates the next delivery-note number, `FS-<year>NNN`. A caller with a user in its
  context must be a member of the company (42501)."""
  raise PortStub("function:generate_delivery_note_number")


# ── Branding constants, invoice font files, Peppol settings (stubs for tenancy.api.01) ───────────────────────

# src/lib/invoices/branding-constants.ts (stub values copied verbatim).
LOGO_UPLOAD_MAX_MB = 10
LOGO_UPLOAD_MAX_BYTES = LOGO_UPLOAD_MAX_MB * 1024 * 1024
INVOICE_FONT_UPLOAD_MAX_MB = 5
INVOICE_FONT_UPLOAD_MAX_BYTES = INVOICE_FONT_UPLOAD_MAX_MB * 1024 * 1024

type InvoiceFontFileFormat = Literal["ttf", "woff"]


def detect_invoice_font_file_format(content: bytes) -> InvoiceFontFileFormat | None:
  """'ttf' or 'woff' by the file's signature, else None."""
  raise PortStub("src/lib/invoices/font-files.ts:detectInvoiceFontFileFormat")


def get_invoice_font_content_type(file_format: InvoiceFontFileFormat) -> str:
  raise PortStub("src/lib/invoices/font-files.ts:getInvoiceFontContentType")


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


def peppol_access_request_schema() -> Any:
  """PeppolAccessRequestSchema: the POST /settings/peppol/access body schema."""
  raise PortStub("src/lib/invoices/peppol-settings-service.ts:PeppolAccessRequestSchema")


async def request_peppol_access_for_company(ctx: PeppolOperationContext, body: Any, *, requester_email: str | None) -> OperationOutcome:
  """The company asks for Peppol access: writes the request row (service role) and tells the operators by mail.
  Success data: {access, created}."""
  raise PortStub("src/lib/invoices/peppol-settings-service.ts:requestPeppolAccessForCompany")


async def get_peppol_registration_status(ctx: PeppolOperationContext) -> OperationOutcome:
  """Receiving status for the company. Success data: {transport, receiving_supported, access, participant,
  registration (the full row or None)}."""
  raise PortStub("src/lib/invoices/peppol-settings-service.ts:getPeppolRegistrationStatus")


async def register_peppol_participant(ctx: PeppolOperationContext) -> OperationOutcome:
  """Publish the company's Peppol identifier for receiving. Success data: {registration}; a transport verdict fails
  with code PEPPOL_REGISTRATION_REJECTED | PEPPOL_REGISTRATION_FAILED and details {reason, code}."""
  raise PortStub("src/lib/invoices/peppol-settings-service.ts:registerPeppolParticipant")


def is_stale_peppol_pending(row: Mapping[str, Any]) -> bool:
  """A pending registration row untouched for more than five minutes."""
  raise PortStub("src/lib/invoices/peppol-registration.ts:isStalePeppolPending")


def can_retry_peppol_registration(row: Mapping[str, Any]) -> bool:
  """Whether the row's stored error code is worth retrying."""
  raise PortStub("src/lib/invoices/peppol-registration.ts:canRetryPeppolRegistration")


@dataclass(frozen=True, slots=True)
class PeppolDeregistration:
  """deregisterCompanyFromPeppolReceiving's result: ok with the closed `registration`, or a failure `code` (a
  transport verdict, PEPPOL_REGISTRATION_REJECTED | PEPPOL_REGISTRATION_FAILED, carries `reason` and `detail`)."""

  ok: bool
  registration: Mapping[str, Any] | None = None
  code: str | None = None
  reason: str | None = None
  detail: str | None = None


async def deregister_company_from_peppol_receiving(session: AsyncSession, company_id: UUID, transport: Any) -> PeppolDeregistration:
  """Withdraw the company's identifier from the Access Point and close its registration row."""
  raise PortStub("src/lib/invoices/peppol-registration.ts:deregisterCompanyFromPeppolReceiving")


def resolve_peppol_transport() -> Any | None:
  """The configured Peppol transport (getPeppolTransportAvailability + getPeppolTransport), or None when no access
  point is switched on."""
  raise PortStub("src/lib/invoices/peppol-transport.ts:getPeppolTransport")


def get_contrast_ratio(hex_fg: str, hex_bg: str) -> float:
  """The WCAG 2.x contrast ratio of two `#rrggbb` colors, in [1, 21] (argument order does not matter). Raises
  ValueError("Invalid hex color: <hex>") on anything else."""
  raise PortStub("src/lib/invoices/contrast-check.ts:getContrastRatio")


# ── Peppol transport and delivery records (needed by events.api.01, POST /webhooks/peppol/qvalia) ──────────────────

# src/lib/invoices/transports/qvalia.ts:QVALIA_PROVIDER (stub: value copied verbatim; invoicing owns it). Pinned, with
# QvaliaApiError, by tests/parity/events/test_parity_events.py.
QVALIA_PROVIDER = "qvalia"


class QvaliaApiError(Exception):
  """src/lib/invoices/transports/qvalia.ts:QvaliaApiError (stub class: invoicing replaces it with the real port, a
  PeppolTransportError). `kind` 'auth' is a refused webhook authentication."""

  def __init__(self, kind: str, message: str, *, http_status: int | None = None, detail: str | None = None) -> None:
    super().__init__(message)
    self.kind = kind
    self.http_status = http_status
    self.detail = detail


def read_qvalia_config_from_env(env: Mapping[str, str | None] | None = None) -> Any:
  """The Qvalia adapter's config (api key, partner and account numbers, base URL, `webhook_secret`,
  `webhook_signing_secret`), or None when it is not configured. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/invoices/transports/qvalia.ts:readQvaliaConfigFromEnv")


def create_qvalia_transport(config: Any) -> Any:
  """The Qvalia PeppolTransport: `verify_webhook(headers=, raw_body=)` returns the verified events (each with
  `provider_submission_id`, `event_code`, `normalized_status`) or raises QvaliaApiError('auth', ...) on refused
  authentication; `retrieve_evidence(submission_id)` returns the provider's evidence items. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/invoices/transports/qvalia.ts:createQvaliaTransport")


async def persist_verified_peppol_event(session: AsyncSession, *, company_id: UUID, event: Any, idempotency_key: str) -> None:
  """Record one verified provider event on its delivery (record_peppol_delivery_event). Stub (PLAN 4.10)."""
  raise PortStub("src/lib/invoices/peppol-delivery.ts:persistVerifiedPeppolEvent")


async def persist_peppol_evidence(session: AsyncSession, *, company_id: UUID, idempotency_key: str, evidence: Any) -> None:
  """Record one evidence item on its delivery (record_peppol_delivery_evidence). Stub (PLAN 4.10)."""
  raise PortStub("src/lib/invoices/peppol-delivery.ts:persistPeppolEvidence")


# src/lib/invoices/matchable-statuses.ts:NON_ISSUED_INVOICE_STATUSES (stub: value copied verbatim, RULINGS ruling 1;
# pinned by tests/parity/bookkeeping/test_parity_owner_values.py): a draft or cancelled invoice is no underlag.
NON_ISSUED_INVOICE_STATUSES: tuple[str, ...] = ("draft", "cancelled")

# src/lib/invoices/matchable-statuses.ts:MATCHABLE_INVOICE_STATUSES / MATCHABLE_SUPPLIER_INVOICE_STATUSES and
# src/lib/invoices/rot-rut-payout-matching.ts:OPEN_ROT_RUT_PAYOUT_STATUSES (stubs: values copied verbatim, RULINGS
# ruling 1; pinned by tests/parity/banking/test_parity_banking_owner_values.py): the statuses a bank transaction can still be
# matched against, as the transactions page filters its reads.
MATCHABLE_INVOICE_STATUSES: tuple[str, ...] = ("sent", "overdue", "partially_paid")
MATCHABLE_SUPPLIER_INVOICE_STATUSES: tuple[str, ...] = ("registered", "approved", "overdue", "partially_paid")
OPEN_ROT_RUT_PAYOUT_STATUSES: tuple[str, ...] = ("generated", "submitted", "paid", "partially_paid")


def escape_like_pattern(value: str) -> str:
  """src/lib/invoices/duplicate-payment-guard.ts escapeLikePattern: the needle truncated to MAX_LIKE_NEEDLE_LENGTH,
  with backslash, % and _ escaped so an ILIKE matches them literally."""
  raise PortStub("src/lib/invoices/duplicate-payment-guard.ts:escapeLikePattern")


def invoice_customer_share(invoice: Mapping[str, Any]) -> Any:
  """src/lib/invoices/customer-share.ts invoiceCustomerShare: the invoice total less the ROT/RUT deduction not yet
  reclaimed (signed like the total), öre-rounded; the total as stored when there is no deduction."""
  raise PortStub("src/lib/invoices/customer-share.ts:invoiceCustomerShare")


def invoice_customer_outstanding(invoice: Mapping[str, Any], paid: Any) -> Any:
  """src/lib/invoices/customer-share.ts invoiceCustomerOutstanding: the customer's share of the invoice (total less
  the ROT/RUT deduction not yet reclaimed) less `paid`, öre-rounded."""
  raise PortStub("src/lib/invoices/customer-share.ts:invoiceCustomerOutstanding")


async def sync_rot_rut_reclaim_after_reversal(session: AsyncSession, company_id: Any, entry_id: Any) -> None:
  """src/lib/invoices/rot-rut-reclaim-reversal.ts syncRotRutReclaimAfterReversal: after a rot_rut_reclaim voucher is
  reversed, close the invoices it reopened and make the begäran reclaimable again."""
  raise PortStub("src/lib/invoices/rot-rut-reclaim-reversal.ts:syncRotRutReclaimAfterReversal")


async def link_invoice_to_voucher(
  session: AsyncSession,
  invoice_id: UUID | str,
  journal_entry_id: UUID | str,
  user_id: UUID | str | None,
  company_id: UUID | str,
  notes: str | None = None,
) -> dict[str, Any]:
  """The `link_invoice_to_voucher(p_invoice_id, p_journal_entry_id, p_user_id, p_company_id, p_notes)` RPC (db_objects:
  invoicing, python_service; SECURITY DEFINER): settle the customer invoice against a posted voucher's 1510 credit
  (accrual) or 19xx debit (kontantmetoden) and write the invoice_payments row. Returns {ok: True, invoice_status,
  paid_amount, remaining_amount, payment_amount, fx_settled_sek, fx_residual_sek, fx_journal_entry_id,
  fx_voucher_number} or {ok: False, code ('LINK_VOUCHER_*'), details}. A plain-SEK voucher settles a foreign invoice
  within the 10 % band, the residual booked as its own verifikat (shortfall 7960/1510, excess 1510/3960; none on
  kontantmetoden for an invoice never booked at issue). Notes over 2000 characters give LINK_VOUCHER_NOTES_TOO_LONG.
  The tenant guard (20260615120000): a signed-in non-member gets LINK_VOUCHER_INVOICE_NOT_FOUND; for a signed-in
  caller the session's user, not `user_id`, is the payment row's user."""
  raise PortStub("function:link_invoice_to_voucher")


def build_batch_allocation_preview(input_: Mapping[str, Any]) -> dict[str, Any]:
  """lib/invoices/batch-allocation-preview.ts buildBatchAllocationPreview: the staged verifikat of a batch allocation
  (`{description, lines, ...}`). `input_` has the TS keys: transaction {amount, currency, date}, bankAccount,
  allocations, invoices (id -> {currency, remaining_amount, total}). One supplier invoice is described "Utbetalning
  leverantörsfaktura" (no number or name, GDPR Art. 25), two or more "Samlingsbetalning <date>"."""
  raise PortStub("src/lib/invoices/batch-allocation-preview.ts:buildBatchAllocationPreview")


# ── src/lib/invoices/duplicate-payment-guard.ts, duplicate-guard-currency.ts, ocr-keys.ts (stubs, PLAN 4.10): needed by
# banking.api.01's invoice-match suggestion (api.transactions.invoice_match_suggestion) on the categorize route.


def duplicate_amount_tolerance_pct() -> float:
  """DUPLICATE_AMOUNT_TOLERANCE_PCT: the ± fraction a payment and an invoice amount may differ by."""
  raise PortStub("src/lib/invoices/duplicate-payment-guard.ts:DUPLICATE_AMOUNT_TOLERANCE_PCT")


def duplicate_date_window_days() -> int:
  """DUPLICATE_DATE_WINDOW_DAYS: the ± days around the payment / invoice date."""
  raise PortStub("src/lib/invoices/duplicate-payment-guard.ts:DUPLICATE_DATE_WINDOW_DAYS")


def normalize_ocr_reference(value: str | None) -> str:
  """normalizeOcrReference: the reference's digits only ('' for none)."""
  raise PortStub("src/lib/invoices/duplicate-payment-guard.ts:normalizeOcrReference")


def matches_normalized_reference(invoice_number: str | None, normalized_reference: str) -> bool:
  """ocr-keys.ts matchesNormalizedReference: whether a normalized bank reference equals the invoice number's bare
  digits or its printed OCR (Luhn check digit appended)."""
  raise PortStub("src/lib/invoices/ocr-keys.ts:matchesNormalizedReference")


def normalize_currency_code(code: str | None) -> str:
  """duplicate-guard-currency.ts normalizeCurrencyCode: upper-cased, None/'' read as SEK."""
  raise PortStub("src/lib/invoices/duplicate-guard-currency.ts:normalizeCurrencyCode")


def plan_amount_sweeps(reference: Mapping[str, Any], pct: float) -> dict[str, Any]:
  """duplicate-guard-currency.ts planAmountSweeps: `{sweeps: [{currency, low, high}], crossCurrencyUnverifiable}`
  for a ComparableAmount `{amount, currency, sek}`: the band in its own currency, plus a kronor band when it is
  foreign and has a SEK value. (The TS's `currencyFilter` is `currency` as a PostgREST or-filter: SEK matches NULL
  too.)"""
  raise PortStub("src/lib/invoices/duplicate-guard-currency.ts:planAmountSweeps")


def magnitudes_within_tolerance(reference: Mapping[str, Any], row: Mapping[str, Any], pct: float) -> bool:
  """duplicate-guard-currency.ts magnitudesWithinTolerance: same currency compares amounts, else both SEK values
  (False when either is None)."""
  raise PortStub("src/lib/invoices/duplicate-guard-currency.ts:magnitudesWithinTolerance")


def invoice_amount_sek(amount: Any, currency: str, total: Any = None, total_sek: Any = None, exchange_rate: Any = None) -> float | None:
  """duplicate-guard-currency.ts invoiceAmountSek: an invoice amount in SEK from a stored conversion (total_sek
  pro-rated, else the rate), None when none establishes one."""
  raise PortStub("src/lib/invoices/duplicate-guard-currency.ts:invoiceAmountSek")


# ── Stubs for banking.api.02 (the /transactions routes) ──


async def detect_duplicate_payment_voucher(session: AsyncSession, args: Mapping[str, Any]) -> dict[str, Any] | None:
  """src/lib/invoices/duplicate-payment-detection.ts detectDuplicatePaymentVoucher: the posted, unlinked verifikat
  whose 19xx leg already books this bank row (`args` {companyId, transactionId, transactionDate, transactionAmount,
  transactionCurrency, transactionAmountSek, transactionExchangeRate}), as a DuplicateVoucherCandidate
  {journal_entry_id, voucher_label, entry_date, description, amount, bank_account_number, reason, amount_verified,
  unverified_reason}, or None. Stub (PLAN 4.10) for banking.api.02 (duplicate-payment-check, match-invoice)."""
  raise PortStub("src/lib/invoices/duplicate-payment-detection.ts:detectDuplicatePaymentVoucher")


async def detect_explaining_voucher_set_for_transaction(session: AsyncSession, company_id: Any, transaction: str | Mapping[str, Any]) -> dict[str, Any] | None:
  """src/lib/invoices/duplicate-payment-detection.ts detectExplainingVoucherSetForTransaction: the set of posted
  unlinked vouchers whose bank legs add up exactly to the row (an id, or the row {id, date, amount, currency,
  amount_sek, exchange_rate, cash_account_id, journal_entry_id}), as an ExplainingVoucherSet {vouchers, total,
  bank_account_number, same_date}, or None. Stub (PLAN 4.10) for banking.api.02 (duplicate-payment-check)."""
  raise PortStub("src/lib/invoices/duplicate-payment-detection.ts:detectExplainingVoucherSetForTransaction")


async def get_best_invoice_match(session: AsyncSession, company_id: Any, transaction: Mapping[str, Any], min_confidence: float = 0.80) -> dict[str, Any] | None:
  """src/lib/invoices/invoice-matching.ts getBestInvoiceMatch: the best open customer invoice for an income row
  ({invoice, confidence, ...}) when its confidence reaches `min_confidence`, else None. Stub (PLAN 4.10) for
  banking.api.02 (batch-match-invoices)."""
  raise PortStub("src/lib/invoices/invoice-matching.ts:getBestInvoiceMatch")


async def load_open_rot_rut_payout_requests(session: AsyncSession, company_id: Any) -> list[dict[str, Any]]:
  """src/lib/invoices/rot-rut-payout-candidates.ts loadOpenRotRutPayoutRequests: the company's open, unsettled ROT/RUT
  payout requests {id, name, deduction_type, status, requested_total, decided_total, settlement_journal_entry_id};
  [] on a read error. Stub (PLAN 4.10) for banking.api.02 (batch-match-invoices)."""
  raise PortStub("src/lib/invoices/rot-rut-payout-candidates.ts:loadOpenRotRutPayoutRequests")


def find_rot_rut_payout_match(transaction: Mapping[str, Any], open_requests: list[dict[str, Any]]) -> dict[str, Any] | None:
  """src/lib/invoices/rot-rut-payout-matching.ts findRotRutPayoutMatch: the one open begäran whose expected payout
  equals a SEK income row ({request, ...}), or None. Stub (PLAN 4.10) for banking.api.02 (batch-match-invoices)."""
  raise PortStub("src/lib/invoices/rot-rut-payout-matching.ts:findRotRutPayoutMatch")


def find_rot_rut_payout_set_match(transaction: Mapping[str, Any], open_requests: list[dict[str, Any]]) -> dict[str, Any] | None:
  """src/lib/invoices/rot-rut-payout-set-matching.ts findRotRutPayoutSetMatch: the exact covering set of open begäran
  whose expected payouts add up to a SEK income row Skatteverket paid as one transfer ({requests, confidence,
  matchMethod, ...}), or None. Stub (PLAN 4.10) for banking.api.08 (ingest)."""
  raise PortStub("src/lib/invoices/rot-rut-payout-set-matching.ts:findRotRutPayoutSetMatch")


def paid_at_from_date(payment_date: str) -> str:
  """src/lib/invoices/paid-at.ts paidAtFromDate: the paid_at timestamp of a settlement on `payment_date`
  (`<date>T12:00:00Z`). Stub (PLAN 4.10) for banking.api.02 (link-journal-entry, match-invoice)."""
  raise PortStub("src/lib/invoices/paid-at.ts:paidAtFromDate")


async def emit_invoice_paid_if_settled(session: AsyncSession, params: Mapping[str, Any]) -> str:
  """src/lib/invoices/paid-events.ts emitInvoicePaidIfSettled: emit invoice.paid when `params.newStatus` is 'paid'
  ({newStatus, invoice, paymentAmount, paymentDate, userId, companyId}); 'emitted' | 'not_fully_paid' |
  'emit_failed'. Stub (PLAN 4.10) for banking.api.02 (link-journal-entry, match-invoice)."""
  raise PortStub("src/lib/invoices/paid-events.ts:emitInvoicePaidIfSettled")


async def record_invoice_payment_row(session: AsyncSession, params: Mapping[str, Any]) -> dict[str, Any]:
  """src/lib/invoices/invoice-payment-row.ts recordInvoicePaymentRow: insert the invoice_payments row for a payment
  ({userId, companyId, invoice {id, currency, exchange_rate, paid_amount}, paymentDate, newPaidAmount,
  journalEntryId, transactionId?, exchangeRate?, notes?}; amount = newPaidAmount minus the prior paid_amount, öre
  rounded); {ok: true, id} or {ok: false, error, code?} (code the SQLSTATE, e.g. 23505). Stub (PLAN 4.10) for
  banking.api.02 (link-journal-entry, match-invoice)."""
  raise PortStub("src/lib/invoices/invoice-payment-row.ts:recordInvoicePaymentRow")


async def clear_settled_invoice_suggestions(
  session: AsyncSession, company_id: Any, kind: str, invoice_id: Any, options: Mapping[str, Any] | None = None
) -> None:
  """src/lib/invoices/clear-settled-invoice-suggestions.ts clearSettledInvoiceSuggestions: null the suggestion
  pointer (potential_invoice_id / potential_supplier_invoice_id / potential_rot_rut_payout_request_id by `kind`) of
  every company transaction still naming the settled invoice, except `options.exceptTransactionId`; a failure is
  logged, never raised. Stub (PLAN 4.10) for banking.api.02 (link-journal-entry, match-invoice,
  match-supplier-invoice)."""
  raise PortStub("src/lib/invoices/clear-settled-invoice-suggestions.ts:clearSettledInvoiceSuggestions")


async def match_transaction_to_rot_rut_payout(session: AsyncSession, user_id: Any, company_id: Any, params: Mapping[str, Any], log: Any) -> dict[str, Any]:
  """src/lib/invoices/rot-rut-match-transaction.ts matchTransactionToRotRutPayout: settle the ROT/RUT begäran
  `params.requestIds` (one, or a Skatteverket bundle) from an income SEK bank row `params.transactionId`, linking the
  row to the one voucher (Debit the row's 19xx, Credit 1513 per begäran). {ok: true, journalEntryId, amount,
  fullyPaid, requests, request?} | {ok: false, kind: 'code', code, details?} | {ok: false, kind: 'error', error,
  stage: 'fetch' | 'book' | 'update', journalEntryId?}. Stub (PLAN 4.10) for banking.api.02's
  POST /transactions/{id}/match-rot-rut-payout."""
  raise PortStub("src/lib/invoices/rot-rut-match-transaction.ts:matchTransactionToRotRutPayout")


def plan_invoice_payment(invoice: Mapping[str, Any], payment_amount_in_invoice_currency: Any, opts: Mapping[str, Any] | None = None) -> dict[str, Any]:
  """src/lib/invoices/apply-invoice-payment.ts planInvoicePayment: the overshoot guard and paid/remaining math of one
  payment against an invoice ({total, paid_amount?, remaining_amount?}), with `opts.absorbOreRounding` letting a
  pure-SEK whole-krona payment settle a sub-krona remainder in full. {ok: true, plan: {newPaidAmount, newRemaining,
  isFullyPaid, newStatus, oreSettled}} or {ok: false, code: 'MATCH_AMOUNT_EXCEEDS_REMAINING', details:
  {transaction_amount, remaining_amount, excess}}. Stub (PLAN 4.10) for banking.api.02 (match-invoice)."""
  raise PortStub("src/lib/invoices/apply-invoice-payment.ts:planInvoicePayment")


def plan_supplier_bank_match(args: Mapping[str, Any]) -> dict[str, Any]:
  """src/lib/invoices/apply-supplier-payment.ts planSupplierBankMatch: the whole payment plan of matching one bank row
  (`args.transaction` {amount (negative), currency, amount_sek?}) to one supplier invoice (`args.invoice` {total,
  paid_amount?, remaining_amount?, currency, exchange_rate?, registration_journal_entry_id?}) under
  `args.accountingMethod`: the 6570 bank fee split, the overshoot guard, öresavrundning (3740), the SEK and
  kursdifferens resolution and the kontantmetoden refusals. {ok: true, plan: {newPaidAmount, newRemaining, isFullyPaid,
  newStatus, oreSettled, settledAmount, bankFeeSek, booking}} (booking {kind: 'cash', settledBankSek?, bankFeeSek} |
  {kind: 'clearing', paymentAmount, exchangeRateDifference?, sekClearingDebt?, bankFeeSek}) or {ok: false, code:
  'MATCH_SI_AMOUNT_EXCEEDS_REMAINING' | 'SI_FX_RATE_MISSING' | 'MATCH_SI_CASH_FX_UNSUPPORTED' |
  'SI_CASH_PARTIAL_UNSUPPORTED', details}. Stub (PLAN 4.10) for banking.api.02 (match-supplier-invoice and its
  preview)."""
  raise PortStub("src/lib/invoices/apply-supplier-payment.ts:planSupplierBankMatch")


async def emit_supplier_invoice_paid_if_settled(session: AsyncSession, params: Mapping[str, Any]) -> str:
  """src/lib/invoices/paid-events.ts emitSupplierInvoicePaidIfSettled: emit supplier_invoice.paid when
  `params.newStatus` is 'paid' ({newStatus, supplierInvoice, paymentAmount, userId, companyId}); 'emitted' |
  'not_fully_paid' | 'emit_failed'. Stub (PLAN 4.10) for banking.api.02 (match-supplier-invoice, match-batch)."""
  raise PortStub("src/lib/invoices/paid-events.ts:emitSupplierInvoicePaidIfSettled")


async def guard_already_explained(
  session: AsyncSession, company_id: Any, transaction: str | Mapping[str, Any], override: Mapping[str, Any], options: Mapping[str, Any] | None = None
) -> dict[str, Any]:
  """src/lib/invoices/already-explained-guard.ts guardAlreadyExplained: detect the posted unlinked vouchers that already
  explain the bank row (detectExplainingVoucherSetForTransaction) and bind the caller's override {force?,
  expected_journal_entry_ids?} to that set: {status: 'clear'} | {status: 'blocked', set, force_rejected} | {status:
  'overridden', set} | {status: 'unverifiable', error} (force with a failed detector). A detector failure calls
  `options.onDetectError` and fails open without force. Stub (PLAN 4.10) for banking.api.02 (match-batch)."""
  raise PortStub("src/lib/invoices/already-explained-guard.ts:guardAlreadyExplained")


def already_explained_details(outcome: Mapping[str, Any]) -> dict[str, Any]:
  """src/lib/invoices/already-explained-guard.ts alreadyExplainedDetails: a 'blocked' outcome's details block
  {vouchers, total, bank_account_number, same_date, force_rejected}. Stub (PLAN 4.10) for banking.api.02 (match-batch)."""
  raise PortStub("src/lib/invoices/already-explained-guard.ts:alreadyExplainedDetails")


async def record_explained_override(
  session: AsyncSession, company_id: Any, transaction_id: str, explaining_set: Mapping[str, Any], audit: Mapping[str, Any], on_error: Any = None
) -> None:
  """src/lib/invoices/already-explained-guard.ts recordExplainedOverride: the BankTransactionDuplicateDismissed
  behandlingshistorik record of an honoured override (dismissed_journal_entry_ids, dismissed_voucher_labels,
  total_ore, bank_account_number, same_date, via); `audit` {actor, via}. Best-effort: a failure calls `on_error`.
  Stub (PLAN 4.10) for banking.api.02 (match-batch)."""
  raise PortStub("src/lib/invoices/already-explained-guard.ts:recordExplainedOverride")


async def find_cash_method_unbooked_allocations(session: AsyncSession, company_id: Any, allocations: list[dict[str, Any]]) -> dict[str, Any]:
  """src/lib/invoices/batch-cash-method-guard.ts findCashMethodUnbookedAllocations: under kontantmetoden, the
  allocations whose invoice has no booking yet (clearing it off 1510/2440 would never book its revenue/cost and moms):
  {ok: true, unbooked: [{kind, id, invoice_number}]} or {ok: false, error} on a lookup failure. Stub (PLAN 4.10) for
  banking.api.02 (match-batch)."""
  raise PortStub("src/lib/invoices/batch-cash-method-guard.ts:findCashMethodUnbookedAllocations")


async def clear_settled_batch_allocation_suggestions(session: AsyncSession, company_id: Any, allocations: list[Mapping[str, Any]], transaction_id: str) -> None:
  """src/lib/invoices/clear-settled-batch-allocations.ts clearSettledBatchAllocationSuggestions: for every allocation
  the batch settled in full (status 'paid'), clearSettledInvoiceSuggestions on its invoice ('invoice' or
  'supplier_invoice') except the source transaction. Best effort. Stub (PLAN 4.10) for banking.api.02 (match-batch)."""
  raise PortStub("src/lib/invoices/clear-settled-batch-allocations.ts:clearSettledBatchAllocationSuggestions")


async def detect_explaining_voucher_sets(session: AsyncSession, args: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
  """src/lib/invoices/duplicate-payment-detection.ts detectExplainingVoucherSets: per bank transaction id, the one set
  (up to EXPLAINING_SET_MAX_VOUCHERS) of unlinked posted verifikat whose bank legs sum exactly to it, as
  ExplainingVoucherSet `{vouchers: [{journal_entry_id, voucher_number, voucher_series, entry_date, description, amount}],
  same_date}`. `args`: {companyId, bankAccountNumber, transactions: [{id, date, amount, currency}]}. Stub (PLAN 4.10)
  for reconciliation.api.01 (items.ts covering-set proposals, #2293)."""
  raise PortStub("src/lib/invoices/duplicate-payment-detection.ts:detectExplainingVoucherSets")


async def sync_draft_vat_headers_for_customer(session: AsyncSession, company_id: UUID | str, customer_id: UUID | str) -> int:
  """Re-derive the VAT header of the customer's open drafts after a customer write. Best effort: answers the number
  of drafts updated and never raises."""
  raise PortStub("src/lib/invoices/sync-draft-vat-headers.ts:syncDraftVatHeadersForCustomer")


async def resolve_supplier_settlement_side(session: AsyncSession, company_id: Any, supplier_invoice_id: str) -> dict[str, str]:
  """src/lib/invoices/supplier-settlement-side.ts resolveSupplierSettlementSide: which voucher line settles the supplier
  invoice, `{side: 'ap_debit' | 'bank_credit', accountPrefix: '244' | '19', entrySide: 'debit' | 'credit'}` from the
  supplier_invoice_settlement_side RPC; a failed or unknown answer is logged and falls back to AP_DEBIT_SIDE
  ({side: 'ap_debit', accountPrefix: '244', entrySide: 'debit'}). Stub (PLAN 4.10), needed by purchasing.api.01
  (GET /supplier-invoices/{id}/voucher-candidates)."""
  raise PortStub("src/lib/invoices/supplier-settlement-side.ts:resolveSupplierSettlementSide")


async def find_matching_vouchers_for_supplier_invoice(
  session: AsyncSession, company_id: Any, invoice: Mapping[str, Any], options: Mapping[str, Any] | None = None
) -> list[dict[str, Any]]:
  """src/lib/invoices/supplier-voucher-matching.ts findMatchingVouchersForSupplierInvoice: the posted verifikat that
  carry the invoice's settlement side and could be its payment, ranked (exact amount + supplier, exact, fuzzy ±1%
  capped at 500 SEK, date proximity). `options` {limit?, dateWindowDays?, settlementSide?}. Stub (PLAN 4.10), needed by
  purchasing.api.01 (GET /supplier-invoices/{id}/voucher-candidates)."""
  raise PortStub("src/lib/invoices/supplier-voucher-matching.ts:findMatchingVouchersForSupplierInvoice")


async def link_supplier_invoice_to_voucher(session: AsyncSession, user_id: Any, company_id: Any, params: Mapping[str, Any]) -> dict[str, Any]:
  """src/lib/invoices/supplier-voucher-matching.ts linkSupplierInvoiceToVoucher: settle the supplier invoice against an
  existing posted verifikat through the link_supplier_invoice_to_voucher RPC (`params` {supplierInvoiceId,
  journalEntryId, notes?}), then emit supplier_invoice.paid when settled, anchor its document and auto-reconcile the
  paying bank row. `{ok: True, result: {invoiceStatus, paidAmount, remainingAmount, paymentAmount, paymentId,
  journalEntryId, reconciledTransactionId}}` or `{ok: False, code: 'LINK_SI_VOUCHER_*', details?}`. Stub (PLAN 4.10),
  needed by purchasing.api.01 (POST /supplier-invoices/{id}/link-to-voucher)."""
  raise PortStub("src/lib/invoices/supplier-voucher-matching.ts:linkSupplierInvoiceToVoucher")


async def find_duplicate_payment_candidates_for_supplier_invoice(session: AsyncSession, params: Mapping[str, Any]) -> list[dict[str, Any]]:
  """src/lib/invoices/duplicate-payment-candidates.ts findDuplicatePaymentCandidatesForSupplierInvoice: the outbound
  bank rows that already look like this payment (`params` {companyId, invoice {supplier_invoice_number,
  payment_reference, supplier_name, currency, total, total_sek, exchange_rate}, paymentAmount (invoice currency),
  paymentDate}): the first distinctive token of the supplier name against merchant_name OR description, a ±2 % band
  per currency, ranked. Each candidate {id, date, amount, description, merchant_name, journal_entry_id, match_reason,
  match_confidence, ...}; [] without a usable supplier name. Stub (PLAN 4.10), needed by purchasing.api.01
  (POST /supplier-invoices/{id}/mark-paid)."""
  raise PortStub("src/lib/invoices/duplicate-payment-candidates.ts:findDuplicatePaymentCandidatesForSupplierInvoice")


async def record_supplier_invoice_duplicate_guard_bypass(session: AsyncSession, input_: Mapping[str, Any]) -> None:
  """src/lib/invoices/duplicate-guard-history.ts recordSupplierInvoiceDuplicateGuardBypass: re-run the detector and
  append one GUARD_BYPASSED audit_log row naming the payment voucher and the candidates the guard would have flagged
  (BFNAR 2013:2 p. 9.16). `input_` {companyId, invoice {id, supplier_invoice_number, payment_reference, supplier_name,
  currency, total, total_sek, exchange_rate}, paymentAmount, paymentDate, paymentAccount, journalEntryId, actor
  {user_id, actor_type}}. Never raises. Stub (PLAN 4.10), needed by purchasing.api.01
  (POST /supplier-invoices/{id}/mark-paid)."""
  raise PortStub("src/lib/invoices/duplicate-guard-history.ts:recordSupplierInvoiceDuplicateGuardBypass")
