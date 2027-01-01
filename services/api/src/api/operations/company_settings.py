# ruff: noqa: E501 (the operations' prose, verbatim)
"""Company settings operations (port of src/lib/operations/company-settings.ts). The rules and side effects live in
api.companies.settings_service, shared with the dashboard's PUT /settings; these definitions only split the settings into doors by
consequence:

- settings.get: everything below, read.
- settings.update: contact, address, invoice layout and payment details, reminders, voucher series, feature toggles (medium: it routes
  customer payments).
- settings.update-tax-profile: VAT, F-skatt, employer registration, fiscal year, accounting method, share capital, the deadline toggles
  (high: regenerates the tax deadlines, changes how the books are kept and declared).
- settings.update-bookkeeping-lock: bookkeeping_locked_through and auto_lock_period_days (high: moving the date back reopens closed
  dates).

Every field in TAX_RELEVANT_FIELDS belongs to the tax profile, so a settings.update never regenerates deadlines because of what it
changed. Not writable over the API at all: entity_type and org_number (the legal identity, fixed at creation) and the payroll fields,
which PATCH /salary/settings owns.
"""

from collections.abc import Iterable, Mapping
from dataclasses import replace
from datetime import date
from typing import Annotated, Any

from pydantic import ConfigDict, Field, create_model

from api.agent.pending.schemas.company_settings import refine_invoice_settings, upgrade_legacy_company_settings_params
from api.common.api_schemas.enums import InvoiceQrModeSchema
from api.common.api_schemas.settings import UpdateSettingsSchema
from api.common.zod import OMIT, RefineCtx, ZBool, ZNumber, ZodModel, ZString, uuid, zod_refine
from api.companies.entity_type import parse_entity_type, uses_personnummer_as_org_number
from api.companies.settings_service import SettingsOutcome, get_company_settings, update_company_settings
from api.customers.personal_number_shape import mask_personnummer
from api.documents.inbox_address import resolve_inbox_address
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
from api.salary.vacation_year import vacation_year_agreement_warnings
from api.vat.service import filed_vat_periods_reopened_by

# settings.update: every column except the tax profile, the lock and the fixed identity.
GENERAL_SETTINGS_FIELDS: tuple[str, ...] = (
  "company_name",
  "address_line1",
  "address_line2",
  "postal_code",
  "city",
  "registered_office",
  "country",
  "phone",
  "email",
  "website",
  "tax_contact_name",
  "tax_contact_phone",
  "tax_contact_email",
  "bank_name",
  "clearing_number",
  "account_number",
  "bankgiro",
  "plusgiro",
  "swish",
  "iban",
  "bic",
  "swedbank_signer_id",
  "swedbank_corporate_pay_id",
  "nordea_signer_id",
  "nordea_agreement_id",
  "invoice_payment_accounts",
  "invoice_prefix",
  "next_invoice_number",
  "next_arrival_number",
  "invoice_default_days",
  "invoice_default_notes",
  "ore_rounding",
  "invoice_show_ocr",
  "invoice_ocr_length_digit",
  "invoice_show_bankgiro",
  "invoice_show_plusgiro",
  "invoice_show_swish",
  "invoice_show_payment_qr",
  "invoice_qr_mode",
  "invoice_show_logo",
  "invoice_show_article_number",
  "invoice_show_company_name",
  "invoice_company_name_position",
  "invoice_late_fee_text",
  "invoice_credit_terms_text",
  "invoice_late_fee_text_en",
  "invoice_credit_terms_text_en",
  "invoice_payment_links_enabled",
  "invoice_send_order",
  "invoice_email_texts",
  "invoice_email_cc_addresses",
  "invoice_email_bcc_addresses",
  "invoice_email_reply_to",
  "invoice_primary_color",
  "invoice_accent_color",
  "invoice_font_family",
  "invoice_header_text",
  "invoice_footer_text",
  "send_invoice_reminders",
  "reminder_days_level_1",
  "reminder_days_level_2",
  "reminder_days_level_3",
  "reminder_text_overrides",
  "reminder_fee_enabled",
  "reminder_fee_amount",
  "reminder_interest_rate_override",
  "default_voucher_series",
  "default_voucher_series_per_source_type",
  "voucher_series_labels",
  "sector_slug",
  "dimensions_enabled",
  "mileage_enabled",
  "sales_orders_enabled",
  "quotes_enabled",
  "proforma_enabled",
  "recurring_invoices_enabled",
  "self_billing_enabled",
  "self_billing_prefix",
  "next_self_billing_number",
  "self_billing_acceptance_text",
  "salary_vacation_year_basis",
)

# settings.update-tax-profile: the legally significant fields.
TAX_PROFILE_FIELDS: tuple[str, ...] = (
  "f_skatt",
  "vat_registered",
  "vat_number",
  "moms_period",
  "vat_taxable_base_over_40m",
  "vat_has_eu_trade",
  "vat_filing_method",
  "periodisk_sammanstallning_enabled",
  "periodisk_sammanstallning_period",
  "periodisk_sammanstallning_filing_method",
  "kontrolluppgifter_enabled",
  "rot_rut_enabled",
  "oss_enabled",
  "ioss_enabled",
  "intrastat_enabled",
  "punktskatt_enabled",
  "fyllnadsinbetalning_enabled",
  "fiscal_year_start_month",
  "preliminary_tax_monthly",
  "preliminary_tax_first_due_date",
  "pays_salaries",
  "employer_registered",
  "employer_seasonal",
  "accounting_method",
  "defer_invoice_booking",
  "aktiekapital",
  "antal_aktier",
)

# settings.update-bookkeeping-lock: the company-wide lock.
BOOKKEEPING_LOCK_FIELDS: tuple[str, ...] = (
  "bookkeeping_locked_through",
  "auto_lock_period_days",
)

# Read-only in the resource: the legal identity and onboarding state.
_IDENTITY_FIELDS: tuple[str, ...] = (
  "entity_type",
  "org_number",
  "onboarding_complete",
)

_RESOURCE_FIELDS = (*_IDENTITY_FIELDS, *GENERAL_SETTINGS_FIELDS, *TAX_PROFILE_FIELDS, *BOOKKEEPING_LOCK_FIELDS)


# ── The settings resource ────────────────────────────────────────────────────────────────────────────────────


def _wire(value: Any) -> Any:
  """A stored date as the text a request sends."""
  return value.isoformat() if isinstance(value, date) else value


def _minimized_org_number(org_number: Any, entity_type: Any) -> str | None:
  """An enskild firma's org number is the owner's personnummer (GDPR Art. 5(1)(c) data minimisation): this read also feeds an agent's
  context, so the last four digits are masked. An unknown legal form is treated as a person; a legal person's number is public."""
  if not isinstance(org_number, str) or org_number == "":
    return None
  if isinstance(entity_type, str) and not uses_personnummer_as_org_number(parse_entity_type(entity_type)):
    return org_number
  return mask_personnummer(org_number)


def to_settings_resource(company_id: Any, row: Mapping[str, Any]) -> Fields:
  """The public settings: company_id, the reference under its public name contact_person (column default_our_reference), and every
  field above, null when unset."""
  resource: Fields = {"company_id": str(company_id), "contact_person": row.get("default_our_reference")}
  resource |= {field: _wire(row.get(field)) for field in _RESOURCE_FIELDS}
  resource["org_number"] = _minimized_org_number(row.get("org_number"), row.get("entity_type"))
  return resource


def _public_keys(values: Mapping[str, Any]) -> Fields:
  """A column-keyed map under public names."""
  return {"contact_person" if key == "default_our_reference" else key: _wire(value) for key, value in values.items()}


def _nullable(tp: Any, names: Iterable[str]) -> Fields:
  return dict.fromkeys(names, (tp | None, ...))


class _SettingsIdentity(ZodModel):
  company_id: Annotated[ZString, uuid()]
  entity_type: ZString | None
  org_number: Annotated[
    ZString | None, Field(description="The company org number. For an enskild firma it is the owner's personnummer and the last four digits are masked.")
  ]
  onboarding_complete: ZBool | None
  contact_person: Annotated[ZString | None, Field(description='Default "Vår referens" on new invoices (column default_our_reference).')]
  invoice_qr_mode: Annotated[
    InvoiceQrModeSchema | None,
    Field(description="The one payment QR code invoice PDFs print (auto, bank_app, swish, payment_link, none). invoice_show_payment_qr is superseded by it."),
  ]


_BOOLEANS: tuple[str, ...] = (
  "ore_rounding",
  "invoice_show_ocr",
  "invoice_ocr_length_digit",
  "invoice_show_bankgiro",
  "invoice_show_plusgiro",
  "invoice_show_swish",
  "invoice_show_payment_qr",
  "invoice_show_logo",
  "invoice_show_article_number",
  "invoice_show_company_name",
  "invoice_payment_links_enabled",
  "send_invoice_reminders",
  "reminder_fee_enabled",
  "dimensions_enabled",
  "mileage_enabled",
  "sales_orders_enabled",
  "quotes_enabled",
  "proforma_enabled",
  "recurring_invoices_enabled",
  "self_billing_enabled",
  "f_skatt",
  "vat_registered",
  "vat_taxable_base_over_40m",
  "vat_has_eu_trade",
  "periodisk_sammanstallning_enabled",
  "kontrolluppgifter_enabled",
  "rot_rut_enabled",
  "oss_enabled",
  "ioss_enabled",
  "intrastat_enabled",
  "punktskatt_enabled",
  "fyllnadsinbetalning_enabled",
  "pays_salaries",
  "employer_registered",
  "employer_seasonal",
  "defer_invoice_booking",
)
_NUMBERS: tuple[str, ...] = (
  "next_invoice_number",
  "next_arrival_number",
  "invoice_default_days",
  "reminder_days_level_1",
  "reminder_days_level_2",
  "reminder_days_level_3",
  "reminder_fee_amount",
  "reminder_interest_rate_override",
  "fiscal_year_start_month",
  "preliminary_tax_monthly",
  "aktiekapital",
  "antal_aktier",
  "auto_lock_period_days",
  "next_self_billing_number",
)
_JSON: tuple[str, ...] = (
  "invoice_payment_accounts",
  "invoice_send_order",
  "invoice_email_texts",
  "invoice_email_cc_addresses",
  "invoice_email_bcc_addresses",
  "reminder_text_overrides",
  "default_voucher_series_per_source_type",
  "voucher_series_labels",
)
_TEXTS = tuple(field for field in _RESOURCE_FIELDS if field not in {*_BOOLEANS, *_NUMBERS, *_JSON, *_SettingsIdentity.model_fields})

SettingsOutput = create_model(
  "SettingsOutput",
  __base__=_SettingsIdentity,
  **_nullable(ZString, _TEXTS),
  **_nullable(ZBool, _BOOLEANS),
  **_nullable(ZNumber, _NUMBERS),
  **dict.fromkeys(_JSON, (Any, ...)),
)
# settings.get only: the updates neither take nor return the inbox address.
SettingsReadOutput = create_model(
  "SettingsReadOutput",
  __base__=SettingsOutput,
  inbox_address=(
    Annotated[
      ZString | None, Field(description="The document inbox address: mail sent or forwarded here becomes an inbox item. Null when the company has no inbox.")
    ],
    ...,
  ),
)
TaxProfileOutput = create_model(
  "TaxProfileOutput",
  __base__=SettingsOutput,
  deadlines_regenerated=(Annotated[ZBool, Field(description="Whether this save regenerated the tax deadlines.")], ...),
)


# ── Inputs ───────────────────────────────────────────────────────────────────────────────────────────────────


def _settings_field(name: str, description: str | None = None) -> tuple[Any, Any]:
  """A field of the dashboard's settings schema, with what the API says of it."""
  info = UpdateSettingsSchema.model_fields[name]
  return Annotated[info.annotation, *info.metadata, Field(description=description or info.description)], info.default


def _settings_fields(names: Iterable[str], descriptions: Mapping[str, str]) -> Fields:
  return {name: _settings_field(name, descriptions.get(name)) for name in names}


class _SettingsInput(ZodModel):
  model_config = ConfigDict(extra="forbid")

  def _require_a_setting(self, ctx: RefineCtx, parameter: str | None = None) -> None:
    """`parameter` is a field that says how to save, not what."""
    if not self.model_fields_set - {parameter}:
      ctx.add("At least one company setting must be supplied")


class _GeneralSettings(_SettingsInput):
  @zod_refine
  def _rules(self) -> None:
    ctx = RefineCtx()
    self._require_a_setting(ctx)
    refine_invoice_settings(self, ctx)
    ctx.done()


class _TaxProfile(_SettingsInput):
  @zod_refine
  def _rules(self) -> None:
    ctx = RefineCtx()
    self._require_a_setting(ctx, "accounting_method_correction_reason")
    ctx.done()


class _BookkeepingLock(_SettingsInput):
  acknowledge_filed_vat_periods: Annotated[
    ZBool, Field(description="Required as true when the move reopens a momsdeklaration period already filed: the refusal names those periods.")
  ] = OMIT

  @zod_refine
  def _rules(self) -> None:
    ctx = RefineCtx()
    self._require_a_setting(ctx, "acknowledge_filed_vat_periods")
    ctx.done()


_GENERAL_DESCRIPTIONS = {
  "bankgiro": "7-8 digit Bankgiro with a valid Luhn check digit. Null or empty string clears it.",
  "plusgiro": "Plusgiro with hyphen and a valid Luhn check digit. Null or empty string clears it.",
  "swedbank_signer_id": "Swedbank SignerID, format 123456789ORI0001, assigned by Swedbank. Written as the initiating party of the pain.001 payment files (supplier payments, tax payments, salaries) of a company whose bank is Swedbank or a savings bank; Swedbank refuses such a file without it. Null or empty string clears it.",
  "swedbank_corporate_pay_id": "Swedbank Corporate Pay agreement id, format 123456789CPO0001, assigned by Swedbank. Written as the debtor id of the pain.001 payment files of a Swedbank company; required together with swedbank_signer_id. Null or empty string clears it.",
  "nordea_signer_id": "Nordea Signer ID, letters and digits (for example NB10000123456), agreed with or assigned by Nordea; Nordea shows it when it refuses a file for the wrong Signer ID. Written as the initiating party (SchmeNm CUST) of the pain.001 payment files (supplier payments, tax payments, salaries) of a company whose bank is Nordea; Nordea refuses such a file without it. Spaces and hyphens are dropped and letters upper-cased. Null or empty string clears it.",
  "nordea_agreement_id": "Nordea CCM (Corporate Cash Management) agreement id, letters and digits, assigned by Nordea: at Nordea Business it starts with NB (for example NB123456). Written as the debtor id (SchmeNm BANK) of the pain.001 payment files of a company whose bank is Nordea; required together with nordea_signer_id, and Nordea rejects a file without it. Spaces and hyphens are dropped and letters upper-cased. Null or empty string clears it.",
  "invoice_email_texts": "Per-language (sv, en) overrides of subject, greeting, body, signoff. Placeholders: {fakturanummer} {kundnamn} {förnamn} {företag} {förfallodatum} {belopp}. Null clears every override.",
}
_TAX_PROFILE_DESCRIPTIONS = {
  "preliminary_tax_first_due_date": "The first förfallodag in Skatteverket's decision on debiterad preliminärskatt, YYYY-MM-DD: no F-skatt payment deadline is created for a month before it. Null clears it.",
  "accounting_method_correction_reason": "Needed to change accounting_method in a fiscal year with posted verifikat: why the setting was wrong (a correction, recorded in the behandlingshistorik).",
}
_BOOKKEEPING_LOCK_DESCRIPTIONS = {
  "bookkeeping_locked_through": "Lock every date on or before this one (YYYY-MM-DD). Null removes the lock.",
  "auto_lock_period_days": "Lock each calendar month automatically this many days after it ends (the settings page offers 30, 60, 90): every night bookkeeping_locked_through is moved forward to the newest month end that many days back, never back. A number above 36500 is stored and locks nothing. Null turns it off.",
}

GeneralSettingsInput = create_model(
  "GeneralSettingsInput",
  __base__=_GeneralSettings,
  contact_person=_settings_field("default_our_reference", "Default \"Vår referens\" on new invoices. Null clears it."),
  **_settings_fields(GENERAL_SETTINGS_FIELDS, _GENERAL_DESCRIPTIONS),
)
TaxProfileInput = create_model(
  "TaxProfileInput",
  __base__=_TaxProfile,
  **_settings_fields((*TAX_PROFILE_FIELDS, "accounting_method_correction_reason"), _TAX_PROFILE_DESCRIPTIONS),
)
BookkeepingLockInput = create_model(
  "BookkeepingLockInput",
  __base__=_BookkeepingLock,
  **_settings_fields(BOOKKEEPING_LOCK_FIELDS, _BOOKKEEPING_LOCK_DESCRIPTIONS),
)


# ── Runs ─────────────────────────────────────────────────────────────────────────────────────────────────────


def _failed(outcome: SettingsOutcome) -> OperationOutcome:
  return OperationOutcome(ok=False, code=outcome.code, message_sv=outcome.message_sv, details=outcome.details, error=outcome.error)


async def _save(ctx: OperationContext, changes: Fields, *, dry_run: bool, refuse_reopening_filed_vat: bool = False) -> OperationOutcome:
  """A settings write through the shared service, its outcome under public names: data is {resource, deadlines_regenerated}. A dry run
  previews the proposed resource plus what changes, what it was, whether the save regenerates the tax deadlines and whether it turns
  dimensions on. A vacation-year basis that needs a kollektivavtal adds a warning: the settings page asks, these doors cannot."""
  outcome = await update_company_settings(
    ctx.session,
    ctx.company_id,
    ctx.user_id,
    ctx.log,
    changes,
    dry_run=dry_run,
    # A staged change (MCP, ?stage=true) runs here when it is approved.
    via="approval" if ctx.pending_operation_id else "api",
    find_reopened_filed_vat_periods=filed_vat_periods_reopened_by,
    refuse_reopening_filed_vat=refuse_reopening_filed_vat,
    pending_operation_id=str(ctx.pending_operation_id) if ctx.pending_operation_id else None,
  )
  if not outcome.ok:
    return _failed(outcome)
  agreement = vacation_year_agreement_warnings(changes.get("salary_vacation_year_basis"))
  if outcome.dry_run:
    preview = outcome.preview
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        **to_settings_resource(ctx.company_id, preview["proposed"]),
        "changes": _public_keys(preview["changes"]),
        "previous": _public_keys(preview["previous"]),
        "deadlines_will_regenerate": preview["deadlines_will_regenerate"],
        "dimension_codes_will_import": preview["dimension_codes_will_import"],
        "warnings": [*preview["warnings"], *agreement],
      },
    )
  return OperationOutcome(
    ok=True,
    data={"resource": to_settings_resource(ctx.company_id, outcome.data["settings"]), "deadlines_regenerated": outcome.data["deadlines_regenerated"]},
    warnings=[*outcome.warnings, *agreement] or None,
  )


async def _get(ctx: OperationContext, _input: Fields, *, dry_run: bool) -> OperationOutcome:
  outcome = await get_company_settings(ctx.session, ctx.company_id, ctx.log)
  if not outcome.ok:
    return _failed(outcome)
  # A failed address read is null, never a failed settings read.
  inbox_address = await resolve_inbox_address(ctx.session, ctx.company_id)
  return OperationOutcome(ok=True, data={**to_settings_resource(ctx.company_id, outcome.data), "inbox_address": inbox_address})


async def _update(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  changes = {"default_our_reference" if key == "contact_person" else key: value for key, value in input_.items()}
  outcome = await _save(ctx, changes, dry_run=dry_run)
  return replace(outcome, data=outcome.data["resource"]) if outcome.ok and not outcome.dry_run else outcome


async def _update_tax_profile(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  outcome = await _save(ctx, input_, dry_run=dry_run)
  if not outcome.ok or outcome.dry_run:
    return outcome
  return replace(outcome, data={**outcome.data["resource"], "deadlines_regenerated": outcome.data["deadlines_regenerated"]})


async def _update_bookkeeping_lock(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  """The service works out the filed VAT periods a move reopens; this door refuses them until the caller acknowledges them."""
  changes = {key: value for key, value in input_.items() if key != "acknowledge_filed_vat_periods"}
  outcome = await _save(ctx, changes, dry_run=dry_run, refuse_reopening_filed_vat=input_.get("acknowledge_filed_vat_periods") is not True)
  if not outcome.ok:
    return outcome
  if not outcome.dry_run:
    return replace(outcome, data=outcome.data["resource"])
  reopened = next((warning for warning in outcome.preview["warnings"] if warning["code"] == "BOOKKEEPING_LOCK_REOPENED_FILED_VAT"), None)
  return replace(outcome, preview={**outcome.preview, "reopened_filed_vat_periods": reopened["message_en"]}) if reopened else outcome


def _bookkeeping_lock_title(input_: Fields, _preview: Fields | None = None) -> str:
  if "bookkeeping_locked_through" not in input_:
    return "Ändra automatisk låsning"
  locked_through = input_["bookkeeping_locked_through"]
  return "Ta bort bokföringslåset" if locked_through is None else f"Lås bokföringen till och med {locked_through}"


_META = {"request_id": "req_...", "api_version": "2026-05-12"}

SETTINGS_GET = Operation(
  id="settings.get",
  kind="read",
  scope="companies:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="Read the company settings.",
    description="Returns every company setting the API can write: contact and address, invoice payment details and layout, invoice email texts and recipients, reminders, voucher series, feature toggles, the tax profile (VAT/moms, F-skatt, employer registration, fiscal year, accounting method, share capital) and the bookkeeping lock, plus the fixed legal identity (entity_type, org_number) and the document inbox address (inbox_address). contact_person is the default \"Vår referens\" on new invoices.",
    use_when="Before creating invoices (payment details must exist), before any settings change, or to learn how the books are kept (accounting_method: accrual = faktureringsmetoden, cash = kontantmetoden; moms_period).",
    do_not_use_for="Payroll settings (GET /salary/settings) or fiscal periods and their locks (GET /fiscal-periods).",
    pitfalls=(
      "Fields that were never set read null, not a default.",
      "bookkeeping_locked_through is the company-wide lock: nothing on or before that date can be booked or changed.",
    ),
    example={
      "response": {
        "data": {
          "accounting_method": "accrual",
          "bankgiro": "991-2346",
          "bookkeeping_locked_through": "2026-06-30",
          "company_id": "aaaa1111-2222-4333-8444-555566667777",
          "company_name": "Acme AB",
          "contact_person": "Anna Andersson",
          "entity_type": "aktiebolag",
          "moms_period": "quarterly",
          "vat_registered": True,
        },
        "meta": _META,
      }
    },
  ),
  input=NoInput,
  output=SettingsReadOutput,
  error_codes=("NOT_FOUND",),
  http=OperationHttpBinding(method="GET", path="/api/v1/companies/:companyId/settings"),
  mcp=OperationMcpBinding(
    name="gnubok_get_company_settings",
    title="Get Company Settings",
    description="Get the company settings: payment and contact details on invoices, invoice email texts, reminders, voucher series, the tax profile (moms, F-skatt, accounting method, fiscal year) and the bookkeeping lock. Use before creating invoices or staging a settings change.",
    keywords=(
      "inställningar",
      "företagsinställningar",
      "momsperiod",
      "bokföringsmetod",
      "bankgiro",
    ),
  ),
  run=_get,
)

SETTINGS_UPDATE = Operation(
  id="settings.update",
  kind="write",
  scope="companies:write",
  risk="medium",
  reversible=True,
  docs=OperationDocs(
    summary="Partially update company settings (contact, invoicing, reminders, voucher series, toggles).",
    description="Patches any subset of the non-legal company settings: contact and address, invoice payment details (bank account, Bankgiro, Plusgiro, Swish, IBAN/BIC, per-currency payment accounts), the Swedbank SignerID and Corporate Pay id for payment files, invoice numbering, layout and branding, invoice email texts and fixed copy recipients, reminders, voucher series, feature toggles and the vacation-year basis. Same rules as the settings page. Owner or admin only. Idempotent (mandatory Idempotency-Key). Dry-runnable.",
    use_when="The payment or contact details on invoices change, invoice texts or reminders should be adjusted, or a feature should be switched on or off.",
    do_not_use_for="VAT, F-skatt, fiscal year, accounting method or share capital (PATCH /settings/tax-profile), the bookkeeping lock (PATCH /settings/bookkeeping-lock), payroll settings (PATCH /salary/settings). entity_type and org_number are fixed.",
    pitfalls=(
      "Only an owner or admin of the company may change settings: other members get 403 FORBIDDEN.",
      "contact_person is stored as default_our_reference: the default \"Vår referens\" on new invoices.",
      "bankgiro and plusgiro must carry a valid Luhn check digit; null or empty string clears them.",
      "iban and bic are what SEK invoices print. The salary, supplier and tax payment files pay from the account the salary is booked on (the primary bank account) with that account's own IBAN; they use iban and bic from here only when that account has no IBAN and is the company's only SEK bank account, or the company has no bank accounts. The bankgiro here is the sender of a Bankgirot LB file.",
      "invoice_email_texts only accepts the placeholders {fakturanummer} {kundnamn} {förnamn} {företag} {förfallodatum} {belopp}.",
      "reminder_days_level_1 < _2 < _3 must hold after the change (stored values fill in the ones not sent).",
      "The booking engine reads default_voucher_series_per_source_type, not default_voucher_series: send the map to move bookings to another series.",
      "salary_vacation_year_basis cannot change while open vacation balances exist.",
      "Turning dimensions_enabled on also registers the dimension codes already on journal lines as archived registry values, as the settings page does; the warning DIMENSION_CODES_IMPORTED says how many.",
    ),
    example={
      "request": {"bankgiro": "991-2346", "contact_person": "Anna Andersson"},
      "response": {
        "data": {
          "bankgiro": "991-2346",
          "company_id": "aaaa1111-2222-4333-8444-555566667777",
          "contact_person": "Anna Andersson",
          "email": "faktura@acme.example",
        },
        "meta": _META,
      },
    },
  ),
  input=GeneralSettingsInput,
  output=SettingsOutput,
  error_codes=(
    "FORBIDDEN",
    "NOT_FOUND",
    "SETTINGS_REMINDER_DAYS_ORDER",
    "SETTINGS_VACATION_BASIS_OPEN_BALANCES",
  ),
  http=OperationHttpBinding(method="PATCH", path="/api/v1/companies/:companyId/settings"),
  mcp=OperationMcpBinding(
    name="gnubok_update_company_settings",
    title="Update Company Settings",
    description="Stage changes to company settings: invoice payment and contact details, invoice texts and layout, reminders, voucher series, feature toggles. VAT, fiscal year and accounting method: gnubok_update_company_tax_profile. Owner/admin only.",
    keywords=(
      "inställningar",
      "företagsinställningar",
      "bankgiro",
      "påminnelser",
      "fakturainställningar",
    ),
    stage=OperationStage(
      pending_type="update_company_settings", title=fixed_title("Uppdatera företagsinställningar"), upgrade_params=upgrade_legacy_company_settings_params
    ),
  ),
  run=_update,
)

SETTINGS_UPDATE_TAX_PROFILE = Operation(
  id="settings.update-tax-profile",
  kind="write",
  scope="companies:write",
  risk="high",
  reversible=True,
  docs=OperationDocs(
    summary="Change the tax and legal profile: VAT, F-skatt, employer registration, fiscal year, accounting method.",
    description="Patches the settings that decide how the books are kept and declared: VAT registration, VAT number and moms period, EU trade and periodisk sammanställning, F-skatt, preliminary tax, employer registration, fiscal year start month, accounting method (faktureringsmetoden/kontantmetoden), deferred invoice booking, share capital and the optional deadline reminders. Runs the settings page rules and, like it, regenerates the tax deadlines. Owner or admin only. Idempotent (mandatory Idempotency-Key). Dry-runnable.",
    use_when="The company registered or deregistered for VAT or as an employer, Skatteverket changed its moms period, the fiscal year or accounting method was changed with the authorities, or an accounting method set wrong at onboarding is corrected.",
    do_not_use_for="Invoice, contact or payment details (PATCH /settings), the bookkeeping lock (PATCH /settings/bookkeeping-lock), entity type or org number (fixed).",
    pitfalls=(
      "Only an owner or admin of the company may change settings: other members get 403 FORBIDDEN.",
      "Saving regenerates the system tax deadlines for this year and next; completed deadlines keep their status.",
      "preliminary_tax_first_due_date removes the open F-skatt deadlines due from today until its month; one already past due stays: remove it under Deadlines in the app or with gnubok_delete_deadline.",
      "vat_registered=true needs vat_number (SE + 12 digits) and moms_period, stored or sent.",
      "vat_registered=false also turns off vat_taxable_base_over_40m, vat_has_eu_trade and periodisk_sammanstallning_enabled.",
      "vat_taxable_base_over_40m requires moms_period=monthly; periodisk sammanställning requires VAT registration and EU trade.",
      "An enskild firma must keep fiscal_year_start_month=1 (BFL 3 kap.).",
      "aktiekapital and antal_aktier are set or cleared together.",
      "accounting_method=cash turns defer_invoice_booking off (deferred booking is accrual only).",
      "defer_invoice_booking=true: sent customer invoices and registered supplier invoices get no verifikat until they are booked with POST /invoices/{id}/book (or /invoices/bulk-book) and POST /supplier-invoices/{id}/book.",
      "accounting_method never changes while an open invoice has no verifikat of its own (409 ACCOUNTING_METHOD_CHANGE_OPEN_INVOICES). Otherwise it changes freely only while the current fiscal year has no posted verifikat; later it is a correction of a wrong setting: send accounting_method_correction_reason (else 409 ACCOUNTING_METHOD_CHANGE_MID_YEAR). The method governs the whole year (BFL 5 kap 2 §); a real move to bokslutsmetoden needs Skatteverket first (ML 7 kap 17 §).",
    ),
    example={
      "request": {"moms_period": "quarterly", "vat_number": "SE556677889901", "vat_registered": True},
      "response": {
        "data": {
          "company_id": "aaaa1111-2222-4333-8444-555566667777",
          "deadlines_regenerated": True,
          "moms_period": "quarterly",
          "vat_number": "SE556677889901",
          "vat_registered": True,
        },
        "meta": _META,
      },
    },
  ),
  input=TaxProfileInput,
  output=TaxProfileOutput,
  error_codes=(
    "FORBIDDEN",
    "NOT_FOUND",
    "SETTINGS_EF_CALENDAR_YEAR",
    "SETTINGS_SHARE_CAPITAL_PAIR",
    "SETTINGS_VAT_NUMBER_REQUIRED",
    "SETTINGS_MOMS_PERIOD_REQUIRED",
    "SETTINGS_VAT_40M_REQUIRES_MONTHLY",
    "SETTINGS_PS_REQUIRES_VAT_AND_EU_TRADE",
    "ACCOUNTING_METHOD_CHANGE_MID_YEAR",
    "ACCOUNTING_METHOD_CHANGE_OPEN_INVOICES",
  ),
  http=OperationHttpBinding(method="PATCH", path="/api/v1/companies/:companyId/settings/tax-profile"),
  mcp=OperationMcpBinding(
    name="gnubok_update_company_tax_profile",
    title="Update Company Tax Profile",
    description="Stage a change to the tax profile: VAT registration and moms period, F-skatt, employer registration, fiscal year start, accounting method, share capital. Approval regenerates the tax deadlines. Owner/admin only.",
    keywords=(
      "momsperiod",
      "momsregistrering",
      "f-skatt",
      "kontantmetoden",
      "faktureringsmetoden",
      "räkenskapsår",
      "arbetsgivarregistrering",
      "aktiekapital",
    ),
    stage=OperationStage(pending_type="update_company_tax_profile", title=fixed_title("Ändra skatte- och momsuppgifter")),
  ),
  run=_update_tax_profile,
)

SETTINGS_UPDATE_BOOKKEEPING_LOCK = Operation(
  id="settings.update-bookkeeping-lock",
  kind="write",
  scope="companies:write",
  risk="high",
  reversible=True,
  docs=OperationDocs(
    summary="Set, move or remove the company-wide bookkeeping lock date.",
    description="Sets bookkeeping_locked_through (nothing dated on or before it can be booked, corrected or attached) and auto_lock_period_days. Moving the date back or clearing it reopens those dates, exactly as the settings page allows; the response then carries the warning BOOKKEEPING_LOCK_MOVED_BACKWARDS. A change of the stored date emits the period.lock_date_changed webhook. Owner or admin only. Idempotent (mandatory Idempotency-Key). Dry-runnable.",
    use_when="A period is reconciled and filed and should be protected, or a locked date must be reopened for a correction.",
    do_not_use_for="Locking or closing a single fiscal period (POST /fiscal-periods/{id}/lock, /close), or correcting a posted verifikat (storno or rättelse).",
    pitfalls=(
      "Only an owner or admin of the company may change settings: other members get 403 FORBIDDEN.",
      "Locking more (a first lock date, or a later one) is refused while an SIE import is still holding a fiscal period (finish the import first). Moving the date back or removing it is always allowed: that is how an SIE undo stopped by the lock date continues.",
      "A backwards move is allowed but high risk. When it reopens a filed momsdeklaration period it is refused with 409 BOOKKEEPING_LOCK_REOPENS_FILED_VAT (details.filed_periods) unless acknowledge_filed_vat_periods is true: reopen a filed period only to book a correction and file a corrected declaration for it.",
      "While auto_lock_period_days is set, a lock date moved back is moved forward again the next night (the automatic lock is a floor). Set auto_lock_period_days to null first to keep the dates open longer.",
    ),
    example={
      "request": {"bookkeeping_locked_through": "2026-06-30"},
      "response": {
        "data": {"auto_lock_period_days": None, "bookkeeping_locked_through": "2026-06-30", "company_id": "aaaa1111-2222-4333-8444-555566667777"},
        "meta": _META,
      },
    },
  ),
  input=BookkeepingLockInput,
  output=SettingsOutput,
  error_codes=(
    "FORBIDDEN",
    "NOT_FOUND",
    "BOOKKEEPING_LOCK_REOPENS_FILED_VAT",
  ),
  http=OperationHttpBinding(method="PATCH", path="/api/v1/companies/:companyId/settings/bookkeeping-lock"),
  mcp=OperationMcpBinding(
    name="gnubok_update_bookkeeping_lock",
    title="Update Bookkeeping Lock",
    description="Stage setting, moving or removing the company-wide lock date (bookkeeping_locked_through) and auto-lock days. Reopening a filed VAT period needs acknowledge_filed_vat_periods. For one fiscal period use gnubok_lock_period. Owner/admin only.",
    keywords=(
      "låsdatum",
      "lås bokföringen",
      "bokföringslås",
      "låst till och med",
      "automatisk låsning",
    ),
    stage=OperationStage(pending_type="update_bookkeeping_lock", title=_bookkeeping_lock_title),
  ),
  run=_update_bookkeeping_lock,
)

COMPANY_SETTINGS_OPERATIONS: tuple[Operation, ...] = (SETTINGS_GET, SETTINGS_UPDATE, SETTINGS_UPDATE_TAX_PROFILE, SETTINGS_UPDATE_BOOKKEEPING_LOCK)
