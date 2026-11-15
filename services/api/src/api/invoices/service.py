"""Invoice services. Stubs for the parts other modules need before invoicing is ported (PLAN 4.10).

The constants are stubs too: their values are copied verbatim from the TS so that request schemas built on them
(lib/api/schemas.ts) import; the invoicing executor replaces them with the real port and closes the stub rows.
"""

from dataclasses import dataclass
from typing import Any, Literal, get_args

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
