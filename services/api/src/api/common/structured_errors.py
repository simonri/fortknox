# ruff: noqa: E501 (Swedish and English messages are kept on one line, verbatim from the TS)
"""Canonical registry of structured error codes used by both REST routes and the MCP server
(lib/errors/structured-errors.ts; the data is generated into api.common.error_registry).

Each entry defines the status errorResponse() answers with, the Swedish user-facing message, the English message for
agents and logs, and an optional remediation. Codes follow `<DOMAIN>_<OPERATION>_<CAUSE>` and are stable forever once
shipped: agents pattern-match on them.
"""

from typing import Any

from api.common.error_entry import StructuredErrorEntry, StructuredErrorRemediation
from api.common.error_registry import DB_CONFLICTS, REGISTRY

__all__ = [
  "StructuredErrorEntry",
  "StructuredErrorRemediation",
  "conflict_code",
  "get_error_entry",
  "has_error_entry",
  "SI_CREATE_INVALID_INPUT_REASONS",
  "list_error_codes",
  "si_create_invalid_input_messages",
]


def conflict_code(db_message: Any) -> str:
  """The response code for a PT409 database refusal: its own code when the raised name is registered in
  DB_CONFLICTS, else the generic CONFLICT."""
  return db_message if isinstance(db_message, str) and db_message in DB_CONFLICTS else "CONFLICT"


def get_error_entry(code: str) -> StructuredErrorEntry | None:
  return REGISTRY.get(code)


def has_error_entry(code: str) -> bool:
  return code in REGISTRY


def list_error_codes() -> list[str]:
  """Every registered code, in the registry's order (test-only in Accounted)."""
  return list(REGISTRY)


# Why a supplier invoice was refused as SI_CREATE_INVALID_INPUT: the stable details.reason every door sends, and the
# sentence each language shows for it. The entry's one sentence was the answer to every refusal, so a customer could
# not tell what to change (crm#1377, #96). A refusal without a listed reason (a column constraint, an older client)
# keeps the entry's sentence.
SI_CREATE_INVALID_INPUT_REASONS: dict[str, dict[str, str]] = {
  "reverse_charge_kind_without_reverse_charge": {
    "message_sv": "Varor eller tjänster väljs bara för en faktura med omvänd skattskyldighet. Slå på omvänd skattskyldighet, eller ta bort valet under Köpet avser.",
    "message_en": "reverse_charge_kind is only accepted with reverse charge: set reverse_charge, or omit reverse_charge_kind.",
  },
  "reverse_charge_kind_not_eu_supplier": {
    "message_sv": "Varor eller tjänster väljs bara för en leverantör i ett annat EU-land. Ändra leverantörens typ till EU-företag om den är det, annars ta bort valet under Köpet avser.",
    "message_en": "reverse_charge_kind is only accepted for a supplier in another EU country (supplier_type eu_business): correct the supplier type, or omit reverse_charge_kind.",
  },
  "inbox_item_requires_private_payment": {
    "message_sv": "Ett underlag från inkorgen registreras här bara som ett utlägg. Välj vem som betalade privat, eller registrera fakturan från inkorgen.",
    "message_en": "inbox_item_id is only accepted with paid_with_private_funds; register a company-paid inbox item with POST /inbox-items/{id}/convert.",
  },
  "inbox_item_not_found": {
    "message_sv": "Underlaget i inkorgen hittades inte. Ladda om sidan och försök igen.",
    "message_en": "inbox_item_id is missing or belongs to another company.",
  },
  "inbox_item_already_booked": {
    "message_sv": "Underlaget i inkorgen är redan bokfört. Ladda om sidan för att se fakturan eller verifikationen.",
    "message_en": "The inbox item is already booked: it has a supplier invoice or a verifikat.",
  },
  "document_unavailable": {
    "message_sv": "Underlaget hittades inte eller sitter redan på en verifikation. Ladda upp fakturan igen och försök på nytt.",
    "message_en": "document_id is missing, belongs to another company, or is already linked to a verifikat.",
  },
  "document_already_used": {
    "message_sv": "Underlaget hör redan till en annan leverantörsfaktura. Ladda upp rätt faktura som underlag.",
    "message_en": "document_id is already the underlag of another supplier invoice.",
  },
  "accrual_with_private_payment": {
    "message_sv": "Ett utlägg kan inte periodiseras, eftersom det bokförs i en enda verifikation när det registreras. Ta bort periodiseringen, eller välj Företaget som betalare.",
    "message_en": "Periodisering (accrual_period_start/end) is not supported with paid_with_private_funds: an utlägg is booked in one verifikat at registration.",
  },
  "accrual_requires_accrual_method": {
    "message_sv": "Periodisering används bara med faktureringsmetoden, och företaget bokför med kontantmetoden. Ta bort periodiseringen från raderna.",
    "message_en": "Periodisering (accrual_period_start/end) requires faktureringsmetoden (accounting_method accrual); this company uses kontantmetoden.",
  },
  "vat_on_non_vat_registered": {
    "message_sv": "Företaget är inte momsregistrerat och kan inte dra av moms. Ange momssats 0 % och radernas belopp inklusive moms.",
    "message_en": "The company is not VAT-registered, so supplier invoice lines cannot carry moms: send vat_rate 0 and the amount including VAT.",
  },
  "expense_claim_lines_invalid": {
    "message_sv": "Utläggets rader kunde inte bokföras. Kontrollera konto och belopp på varje rad och försök igen.",
    "message_en": "The expense claim lines are invalid: details.detail names the rule.",
  },
  "due_date_underivable": {
    "message_sv": "Underlaget saknar förfallodatum och fakturadatumet kan inte läsas som ett datum. Ange fakturadatum och förfallodatum och försök igen.",
    "message_en": "The underlag has no due date and its invoice date is not an ISO date, so no due date can be derived: pass invoice_date_override or due_date_override.",
  },
  "total_missing": {
    "message_sv": "Underlaget saknar ett totalbelopp. Ange fakturans totalbelopp från underlaget och försök igen.",
    "message_en": "The underlag has no usable total: set totals.total from the underlag, then retry.",
  },
  "invoice_date_missing": {
    "message_sv": "Underlaget saknar fakturadatum. Ange fakturadatumet från underlaget och försök igen.",
    "message_en": "No invoice date was read from the underlag: pass invoice_date_override from the underlag, then retry.",
  },
  "invoice_number_missing": {
    "message_sv": "Underlaget saknar fakturanummer. Ange leverantörens fakturanummer från underlaget och försök igen.",
    "message_en": "No invoice number was read from the underlag: set invoice.invoiceNumber from the underlag, then retry.",
  },
  "lines_missing": {
    "message_sv": "Underlaget saknar fakturarader. Lägg in raderna från underlaget och försök igen.",
    "message_en": "No line items were read from the underlag: set lineItems from the underlag, then retry.",
  },
  "vat_treatment_unstated": {
    "message_sv": "Underlaget visar ingen moms och leverantören är inte ett utländskt företag, så momsbehandlingen kan inte läsas från det. Ange om köpet är momsfritt eller har omvänd betalningsskyldighet.",
    "message_en": "The underlag shows no VAT and the supplier is not typed EU or non-EU: state the VAT treatment (exempt or reverse_charge) from the underlag.",
  },
  "limited_deduction_without_seller_vat": {
    "message_sv": "Begränsat momsavdrag gäller bara avdragsgill moms som leverantören tagit ut, inte när företaget saknar momsregistrering eller köpet har omvänd skattskyldighet, är momsfritt eller är export.",
    "message_en": "vat_deduction_share only applies to deductible Swedish moms the supplier charged: not for a company outside the VAT register, nor under reverse charge, exempt or export. Omit it.",
  },
  "limited_deduction_line_without_vat": {
    "message_sv": "Begränsat momsavdrag kan bara anges på en fakturarad med svensk moms. Kontrollera radnumret och radens momssats.",
    "message_en": "vat_deduction_share names a line without Swedish moms, or a line the invoice does not have: lines are numbered as in items_preview.",
  },
}


def si_create_invalid_input_messages(details: Any) -> dict[str, str] | None:
  """The sentences for a SI_CREATE_INVALID_INPUT refusal's details.reason, or None when it names none listed."""
  reason = details.get("reason") if isinstance(details, dict) else None
  if not isinstance(reason, str) or reason not in SI_CREATE_INVALID_INPUT_REASONS:
    return None
  return SI_CREATE_INVALID_INPUT_REASONS[reason]
