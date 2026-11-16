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

# src/lib/invoices/payment-accounts.ts:NON_IBAN_CURRENCIES (stub: value copied verbatim)
NON_IBAN_CURRENCIES = ("USD", "GBP")

# src/lib/invoices/recurring-placeholders.ts:PERIOD_PLACEHOLDER_REQUIRES_START_MESSAGE (stub: value copied verbatim)
PERIOD_PLACEHOLDER_REQUIRES_START_MESSAGE = "Ange Periodstart för att kunna använda {periodstart}, {periodslut} och {nästa periodstart}."


@dataclass(frozen=True, slots=True)
class DeductionLineIssue:
  index: int
  field: Literal["work_type", "labor_hours", "deduction_type"]
  code: str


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
