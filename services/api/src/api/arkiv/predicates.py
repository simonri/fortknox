"""The controlled vocabulary of company facts (port of src/lib/arkiv/facts/predicates.ts). A predicate names one thing that is
true about the company, an agreement or a party; free-text predicates never exist. FIELD_PREDICATES says which settled
field of which extraction schema feeds which predicate, and which field dates the start of its validity."""

from dataclasses import dataclass
from typing import Literal, NotRequired, TypedDict

type FactSubjectKind = Literal["company", "agreement", "party"]
type PredicateKind = Literal["text", "amount", "date", "int", "percent", "enum", "orgnr"]


@dataclass(frozen=True, slots=True)
class PredicateDef:
  predicate: str
  label: str
  """Swedish label for people."""
  kind: PredicateKind
  subject: FactSubjectKind
  single_valued: bool
  """One live value at a time; a new reading supersedes the old one."""


def _company(predicate: str, label: str, kind: PredicateKind) -> PredicateDef:
  return PredicateDef(predicate, label, kind, "company", single_valued=True)


def _agreement(predicate: str, label: str, kind: PredicateKind) -> PredicateDef:
  return PredicateDef(predicate, label, kind, "agreement", single_valued=True)


def _many(predicate: str, label: str, kind: PredicateKind) -> PredicateDef:
  """A company fact that accumulates: every meeting's decisions, every filing."""
  return PredicateDef(predicate, label, kind, "company", single_valued=False)


PREDICATES: dict[str, PredicateDef] = {
  p.predicate: p
  for p in (
    _company("legal_name", "Registrerat namn", "text"),
    _company("org_number", "Organisationsnummer", "orgnr"),
    _company("registered_office", "Säte", "text"),
    _company("postal_address", "Postadress", "text"),
    _company("registration_date", "Registrerat", "date"),
    _company("share_capital", "Aktiekapital", "amount"),
    _company("share_count", "Antal aktier", "int"),
    _company("board", "Styrelse", "text"),
    _company("signatories_rule", "Firmateckning", "text"),
    _company("auditor", "Revisor", "text"),
    _company("fiscal_year", "Räkenskapsår", "text"),
    _company("business_description", "Verksamhet", "text"),
    _company("f_skatt", "F-skatt", "enum"),
    _company("vat_registered", "Momsregistrerad", "enum"),
    _company("vat_period", "Momsperiod", "text"),
    _company("vat_method", "Redovisningsmetod", "text"),
    _company("employer_registered", "Arbetsgivarregistrerad", "enum"),
    # From the ledger and the registers, without a document (api.arkiv.facts.derive_company).
    _company("monthly_salary_cost", "Lönekostnad per månad", "amount"),
    _company("revenue_12m", "Omsättning senaste tolv månaderna", "amount"),
    _company("loan_balance", "Lån på balansräkningen", "amount"),
    _company("employee_count", "Anställda i lönesystemet", "int"),
    _company("accounting_method", "Bokföringsmetod", "text"),
    _company("sni_codes", "Bransch (SNI)", "text"),
    _company("beneficial_owners", "Verkliga huvudmän", "text"),
    _company("employee_range_registry", "Anställda enligt registret", "text"),
    _many("monthly_cost_baseline", "Typisk månadskostnad", "text"),
    _many("top_counterparty", "Största motpart", "text"),
    _many("bank_connection", "Bankkoppling", "text"),
    _agreement("counterparty_name", "Motpart", "text"),
    _agreement("counterparty_org_number", "Motpartens organisationsnummer", "orgnr"),
    _agreement("premises_address", "Lokal", "text"),
    _agreement("object_description", "Objekt", "text"),
    _agreement("service_description", "Tjänst", "text"),
    _agreement("loan_number", "Lånenummer", "text"),
    _agreement("amount", "Belopp per period", "amount"),
    _agreement("currency", "Valuta", "text"),
    _agreement("principal", "Lånebelopp", "amount"),
    _agreement("interest_rate", "Ränta", "percent"),
    _agreement("interest_terms", "Räntevillkor", "text"),
    _agreement("term_months", "Löptid i månader", "int"),
    _agreement("starts_on", "Startdatum", "date"),
    _agreement("ends_on", "Slutdatum", "date"),
    _agreement("notice_months", "Uppsägningstid i månader", "int"),
    _agreement("notice_period", "Uppsägningstid", "text"),
    _agreement("renewal_terms", "Förlängning", "text"),
    _agreement("auto_renewal", "Förlängs automatiskt", "enum"),
    _agreement("deposit_amount", "Deposition", "amount"),
    _agreement("index_clause", "Indexklausul", "text"),
    _agreement("residual_value", "Restvärde", "amount"),
    _agreement("first_payment", "Första förhöjd avgift", "amount"),
    _agreement("amortisation_free_months", "Amorteringsfria månader", "int"),
    _agreement("instalment_frequency", "Amorteringsfrekvens", "text"),
    _agreement("security", "Säkerhet", "text"),
    _agreement("conversion_terms", "Konverteringsvillkor", "text"),
    _agreement("fee_period", "Betalningsperiod", "enum"),
    _agreement("signed_on", "Undertecknat", "date"),
    _agreement("policy_number", "Försäkringsnummer", "text"),
    _agreement("cover_description", "Omfattning", "text"),
    _agreement("deductible_amount", "Självrisk", "amount"),
    _agreement("employee_name", "Anställd", "text"),
    _agreement("role_title", "Befattning", "text"),
    _agreement("employment_form", "Anställningsform", "enum"),
    _agreement("hours_per_week", "Arbetstid per vecka", "amount"),
    _agreement("vacation_days", "Semesterdagar", "int"),
    _agreement("collective_agreement", "Kollektivavtal", "text"),
    _agreement("parties_summary", "Parter", "text"),
    _agreement("transfer_restrictions", "Överlåtelsebegränsningar", "text"),
    _agreement("drag_along", "Drag along", "enum"),
    _agreement("tag_along", "Tag along", "enum"),
    _agreement("board_composition", "Styrelsens sammansättning", "text"),
    _agreement("reserved_matters", "Beslut som kräver samtycke", "text"),
    _agreement("investment_amount", "Investerat belopp", "amount"),
    _agreement("shares_subscribed", "Tecknade aktier", "int"),
    _agreement("price_per_share", "Pris per aktie", "amount"),
    _agreement("pre_money_valuation", "Värdering före emission", "amount"),
    _agreement("closing_on", "Tillträde", "date"),
    _agreement("subject", "Avtalet gäller", "text"),
    _many("minutes_decisions", "Beslut i protokoll", "text"),
    _many("dividend_decided", "Beslutad utdelning", "amount"),
    _company("board_elected", "Vald styrelse", "text"),
    _company("auditor_elected", "Vald revisor", "text"),
    _company("share_issue_price", "Teckningskurs", "amount"),
    _company("annual_revenue", "Nettoomsättning", "amount"),
    _company("annual_net_result", "Årets resultat", "amount"),
    _company("annual_total_assets", "Balansomslutning", "amount"),
    _company("annual_equity", "Eget kapital", "amount"),
    _company("employees_average", "Medelantal anställda", "amount"),
    _company("auditor_report", "Revisionsberättelse", "enum"),
    _many("bolagsverket_filing", "Anmält till Bolagsverket", "text"),
  )
}

PREDICATE_LABELS: dict[str, str] = {p.predicate: p.label for p in PREDICATES.values()}


def predicate_def(predicate: str) -> PredicateDef | None:
  return PREDICATES.get(predicate)


class FieldPredicate(TypedDict):
  field: str
  predicate: str
  validFromField: NotRequired[str]
  """The field that dates when the value starts to hold; none means unknown."""
  validToField: NotRequired[str]
  """The field that dates when the value stops holding (an annual figure's year end)."""


FIELD_PREDICATES: dict[str, list[FieldPredicate]] = {
  "registration.bolagsverket": [
    {"field": "company_name", "predicate": "legal_name"},
    {"field": "org_number", "predicate": "org_number"},
    {"field": "registered_office", "predicate": "registered_office"},
    {"field": "postal_address", "predicate": "postal_address"},
    {"field": "registration_date", "predicate": "registration_date"},
    {"field": "share_capital", "predicate": "share_capital"},
    {"field": "share_count", "predicate": "share_count"},
    {"field": "board_members", "predicate": "board"},
    {"field": "signatories_rule", "predicate": "signatories_rule"},
    {"field": "auditor", "predicate": "auditor"},
    {"field": "fiscal_year", "predicate": "fiscal_year"},
    {"field": "business_description", "predicate": "business_description"},
  ],
  "decision.skatteverket": [
    {"field": "f_skatt", "predicate": "f_skatt", "validFromField": "f_skatt_from"},
    {"field": "vat_registered", "predicate": "vat_registered", "validFromField": "vat_from"},
    {"field": "vat_period", "predicate": "vat_period"},
    {"field": "vat_method", "predicate": "vat_method"},
    {"field": "employer_registered", "predicate": "employer_registered", "validFromField": "employer_from"},
  ],
  "agreement.rental": [
    {"field": "landlord_name", "predicate": "counterparty_name"},
    {"field": "landlord_org_number", "predicate": "counterparty_org_number"},
    {"field": "premises_address", "predicate": "premises_address"},
    {"field": "starts_on", "predicate": "starts_on"},
    {"field": "ends_on", "predicate": "ends_on"},
    {"field": "notice_months", "predicate": "notice_months"},
    {"field": "renewal_terms", "predicate": "renewal_terms"},
    {"field": "deposit_amount", "predicate": "deposit_amount"},
    {"field": "index_clause", "predicate": "index_clause"},
    {"field": "signed_on", "predicate": "signed_on"},
    {"field": "monthly_rent", "predicate": "amount"},
    {"field": "rent_currency", "predicate": "currency"},
  ],
  "agreement.lease": [
    {"field": "lessor_name", "predicate": "counterparty_name"},
    {"field": "lessor_org_number", "predicate": "counterparty_org_number"},
    {"field": "object_description", "predicate": "object_description"},
    {"field": "currency", "predicate": "currency"},
    {"field": "term_months", "predicate": "term_months"},
    {"field": "starts_on", "predicate": "starts_on"},
    {"field": "ends_on", "predicate": "ends_on"},
    {"field": "residual_value", "predicate": "residual_value"},
    {"field": "first_payment", "predicate": "first_payment"},
    {"field": "interest_rate", "predicate": "interest_rate"},
    {"field": "signed_on", "predicate": "signed_on"},
    {"field": "monthly_fee", "predicate": "amount"},
  ],
  "agreement.loan": [
    {"field": "lender_name", "predicate": "counterparty_name"},
    {"field": "lender_org_number", "predicate": "counterparty_org_number"},
    {"field": "principal", "predicate": "principal"},
    {"field": "currency", "predicate": "currency"},
    {"field": "interest_rate", "predicate": "interest_rate"},
    {"field": "interest_terms", "predicate": "interest_terms"},
    {"field": "term_months", "predicate": "term_months"},
    {"field": "amortisation_free_months", "predicate": "amortisation_free_months"},
    {"field": "instalment_frequency", "predicate": "instalment_frequency"},
    {"field": "security", "predicate": "security"},
    {"field": "conversion_terms", "predicate": "conversion_terms"},
    {"field": "loan_number", "predicate": "loan_number"},
    {"field": "signed_on", "predicate": "signed_on"},
    {"field": "disbursed_on", "predicate": "starts_on"},
    {"field": "maturity_on", "predicate": "ends_on"},
    {"field": "instalment_amount", "predicate": "amount"},
  ],
  "agreement.subscription": [
    {"field": "provider_name", "predicate": "counterparty_name"},
    {"field": "provider_org_number", "predicate": "counterparty_org_number"},
    {"field": "service_description", "predicate": "service_description"},
    {"field": "currency", "predicate": "currency"},
    {"field": "fee_period", "predicate": "fee_period"},
    {"field": "starts_on", "predicate": "starts_on"},
    {"field": "ends_on", "predicate": "ends_on"},
    {"field": "notice_period", "predicate": "notice_period"},
    {"field": "auto_renewal", "predicate": "auto_renewal"},
    {"field": "signed_on", "predicate": "signed_on"},
    {"field": "fee_amount", "predicate": "amount"},
  ],
  "agreement.insurance": [
    {"field": "insurer_name", "predicate": "counterparty_name"},
    {"field": "insurer_org_number", "predicate": "counterparty_org_number"},
    {"field": "policy_number", "predicate": "policy_number"},
    {"field": "cover_description", "predicate": "cover_description"},
    {"field": "currency", "predicate": "currency"},
    {"field": "deductible_amount", "predicate": "deductible_amount"},
    {"field": "starts_on", "predicate": "starts_on"},
    {"field": "ends_on", "predicate": "ends_on"},
    {"field": "notice_months", "predicate": "notice_months"},
    {"field": "auto_renewal", "predicate": "auto_renewal"},
    {"field": "signed_on", "predicate": "signed_on"},
    {"field": "premium_amount", "predicate": "amount"},
    {"field": "premium_period", "predicate": "fee_period"},
  ],
  "agreement.employment": [
    {"field": "employee_name", "predicate": "employee_name"},
    {"field": "role_title", "predicate": "role_title"},
    {"field": "employment_form", "predicate": "employment_form"},
    {"field": "starts_on", "predicate": "starts_on"},
    {"field": "ends_on", "predicate": "ends_on"},
    {"field": "currency", "predicate": "currency"},
    {"field": "hours_per_week", "predicate": "hours_per_week"},
    {"field": "vacation_days", "predicate": "vacation_days"},
    {"field": "notice_months", "predicate": "notice_months"},
    {"field": "collective_agreement", "predicate": "collective_agreement"},
    {"field": "signed_on", "predicate": "signed_on"},
    {"field": "monthly_salary", "predicate": "amount"},
  ],
  "agreement.shareholder": [
    {"field": "parties_summary", "predicate": "parties_summary"},
    {"field": "transfer_restrictions", "predicate": "transfer_restrictions"},
    {"field": "drag_along", "predicate": "drag_along"},
    {"field": "tag_along", "predicate": "tag_along"},
    {"field": "board_composition", "predicate": "board_composition"},
    {"field": "reserved_matters", "predicate": "reserved_matters"},
    {"field": "ends_on", "predicate": "ends_on"},
    {"field": "signed_on", "predicate": "signed_on"},
    {"field": "effective_on", "predicate": "starts_on"},
  ],
  "agreement.investment": [
    {"field": "investor_name", "predicate": "counterparty_name"},
    {"field": "investor_org_number", "predicate": "counterparty_org_number"},
    {"field": "investment_amount", "predicate": "investment_amount"},
    {"field": "currency", "predicate": "currency"},
    {"field": "price_per_share", "predicate": "price_per_share"},
    {"field": "pre_money_valuation", "predicate": "pre_money_valuation"},
    {"field": "closing_on", "predicate": "closing_on"},
    {"field": "signed_on", "predicate": "signed_on"},
    {"field": "share_count", "predicate": "shares_subscribed"},
  ],
  "agreement.customer": [
    {"field": "customer_name", "predicate": "counterparty_name"},
    {"field": "customer_org_number", "predicate": "counterparty_org_number"},
    {"field": "service_description", "predicate": "service_description"},
    {"field": "currency", "predicate": "currency"},
    {"field": "fee_period", "predicate": "fee_period"},
    {"field": "starts_on", "predicate": "starts_on"},
    {"field": "ends_on", "predicate": "ends_on"},
    {"field": "notice_months", "predicate": "notice_months"},
    {"field": "signed_on", "predicate": "signed_on"},
    {"field": "fee_amount", "predicate": "amount"},
  ],
  "agreement.other": [
    {"field": "counterparty_name", "predicate": "counterparty_name"},
    {"field": "counterparty_org_number", "predicate": "counterparty_org_number"},
    {"field": "subject", "predicate": "subject"},
    {"field": "amount", "predicate": "amount"},
    {"field": "currency", "predicate": "currency"},
    {"field": "starts_on", "predicate": "starts_on"},
    {"field": "ends_on", "predicate": "ends_on"},
    {"field": "notice_months", "predicate": "notice_months"},
    {"field": "signed_on", "predicate": "signed_on"},
  ],
  "minutes.board": [
    {"field": "decisions", "predicate": "minutes_decisions", "validFromField": "meeting_date"},
  ],
  "minutes.agm": [
    {"field": "decisions", "predicate": "minutes_decisions", "validFromField": "meeting_date"},
    {"field": "dividend_amount", "predicate": "dividend_decided", "validFromField": "meeting_date"},
    {"field": "board_elected", "predicate": "board_elected", "validFromField": "meeting_date"},
    {"field": "auditor_elected", "predicate": "auditor_elected", "validFromField": "meeting_date"},
  ],
  "share_subscription_list": [
    {"field": "price_per_share", "predicate": "share_issue_price", "validFromField": "decision_date"},
  ],
  "annual_report": [
    {"field": "revenue", "predicate": "annual_revenue", "validFromField": "fiscal_year_start", "validToField": "fiscal_year_end"},
    {"field": "net_result", "predicate": "annual_net_result", "validFromField": "fiscal_year_start", "validToField": "fiscal_year_end"},
    {"field": "total_assets", "predicate": "annual_total_assets", "validFromField": "fiscal_year_start", "validToField": "fiscal_year_end"},
    {"field": "equity", "predicate": "annual_equity", "validFromField": "fiscal_year_start", "validToField": "fiscal_year_end"},
    {"field": "employees_average", "predicate": "employees_average", "validFromField": "fiscal_year_start", "validToField": "fiscal_year_end"},
    {"field": "auditor_report", "predicate": "auditor_report", "validFromField": "fiscal_year_start", "validToField": "fiscal_year_end"},
  ],
  "filing.bolagsverket": [
    {"field": "changes_summary", "predicate": "bolagsverket_filing", "validFromField": "filed_on"},
  ],
}


def has_fact_predicates(schema_type: str | None) -> bool:
  """Schemas whose settled fields become facts."""
  return bool(schema_type) and schema_type in FIELD_PREDICATES
