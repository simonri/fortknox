"""Company settings (port of src/lib/company/settings-service.ts, ported early by tenancy.api.02 for the dashboard's
PUT /settings; the v1 settings operations and their MCP tools call the same service).

Every door gets the same rules and side effects:

  - owner/admin only. The dashboard checks it in with_route_context (require_admin) and passes admin_verified; the
    API-key and MCP doors read the caller's membership role here. The invoice-recipient and payment-instruction
    fields are re-checked the same way on every door;
  - reminder thresholds strictly increasing;
  - org_number is fixed once onboarding is complete (legal identifier);
  - a form whose fiscal year is locked to the calendar year keeps a calendar year (BFL 3 kap.);
  - aktiekapital and antal aktier are set together (ÅRL 5 kap 34 §);
  - the vacation-year basis cannot move while open vacation balances exist;
  - VAT coherence (turning registration off retires the VAT-dependent flags, a registered company needs a VAT
    number and a moms period, a taxable base over SEK 40 million means monthly moms, periodisk sammanställning
    needs registration and EU trade);
  - kontantmetoden has no deferred invoice booking (accrual only);
  - payment instructions are written through to the default payee cash account FIRST, so a failure writes nothing;
  - tax deadlines are regenerated when a tax-relevant field is saved, or when the company has no system tax
    deadlines at all (self-heal); a failed regeneration never fails the save;
  - turning dimensions on registers the dimension codes already on journal lines; a failed registration is a
    warning, never a failed save.

A dry run performs every read and every check and writes nothing.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Literal

from sqlalchemy import Date, select, text, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent import service as operations
from api.cash_accounts import service as cash_accounts
from api.common.port_stub import PortStub
from api.companies.entity_type import fiscal_year_locked_to_calendar, is_entity_type
from api.deadlines import service as tax_deadlines
from api.dimensions import service as dimensions
from api.models.tenancy import CompanySettings

SETTINGS_NOT_FOUND = "Inställningarna hittades inte."

# Which door a save came through (the event's LockDateChangeVia): the settings page, a direct v1 call, the approval of
# a staged change, or the automatic lock.
type LockDateChangeVia = Literal["app", "api", "approval", "auto_lock"]

# filedVatPeriodsReopenedBy(session, company_id, before, after): the filed periods ({tax_period, ...}) a lock date move
# reopens. Passed in by the door (lib/vat is a block the settings kernel may not import).
type ReopenedFiledVatLookup = Callable[[AsyncSession, Any, str | None, str | None], Awaitable[list[dict[str, Any]]]]

# Every column the settings body can write (toUpdatePayload), in the TS's order.
UPDATE_COLUMNS: tuple[str, ...] = (
  "entity_type",
  "company_name",
  "org_number",
  "address_line1",
  "address_line2",
  "postal_code",
  "city",
  "registered_office",
  "country",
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
  "tax_contact_name",
  "tax_contact_phone",
  "tax_contact_email",
  "fiscal_year_start_month",
  "preliminary_tax_monthly",
  "aktiekapital",
  "antal_aktier",
  "employer_registered",
  "employer_seasonal",
  "bank_name",
  "clearing_number",
  "account_number",
  "bankgiro",
  "plusgiro",
  "swish",
  "iban",
  "bic",
  "invoice_payment_accounts",
  "accounting_method",
  "defer_invoice_booking",
  "invoice_prefix",
  "next_invoice_number",
  "next_arrival_number",
  "invoice_default_days",
  "invoice_default_notes",
  "default_our_reference",
  "phone",
  "email",
  "website",
  "pays_salaries",
  "sector_slug",
  "bookkeeping_locked_through",
  "auto_lock_period_days",
  "default_voucher_series",
  "default_voucher_series_per_source_type",
  "voucher_series_labels",
  "ore_rounding",
  "invoice_show_ocr",
  "invoice_show_bankgiro",
  "invoice_show_plusgiro",
  "invoice_show_swish",
  "invoice_show_payment_qr",
  "invoice_qr_mode",
  "invoice_show_logo",
  "invoice_show_company_name",
  "invoice_company_name_position",
  "invoice_late_fee_text",
  "invoice_credit_terms_text",
  "invoice_payment_links_enabled",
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
  "ai_flow_enabled",
  "dimensions_enabled",
  "mileage_enabled",
  "sales_orders_enabled",
  "quotes_enabled",
  "proforma_enabled",
  "recurring_invoices_enabled",
  "self_billing_enabled",
  "preferred_payment_format",
  "salary_pay_day",
  "salary_default_bank",
  "salary_net_rounding",
  "salary_payslip_show_employer_cost",
  "salary_payslip_show_breakdown",
  "salary_calculation_policy",
  "salary_deviation_period",
  "salary_vacation_year_basis",
)

_RECIPIENT_FIELDS = ("invoice_email_cc_addresses", "invoice_email_bcc_addresses", "invoice_email_reply_to")
_PAYMENT_FIELDS = ("invoice_payment_accounts", "bank_name", "clearing_number", "account_number", "bankgiro", "plusgiro", "swish", "iban", "bic")


@dataclass(slots=True)
class SettingsOutcome:
  """OperationOutcome of the settings service: ok with `data` (or a dry-run `preview`) and `warnings`, or a failure
  with a thrown `error` or a registry `code` (with `message_sv`, `details`)."""

  ok: bool
  data: Any = None
  dry_run: bool = False
  preview: Any = None
  warnings: list[dict[str, str]] = field(default_factory=list)
  code: str | None = None
  message_sv: str | None = None
  details: dict[str, Any] | None = None
  error: BaseException | Any = None


def _refuse(code: str, message_sv: str | None = None, details: dict[str, Any] | None = None) -> SettingsOutcome:
  return SettingsOutcome(ok=False, code=code, message_sv=message_sv, details=details)


@dataclass(frozen=True, slots=True)
class VacationBasisChangeCheck:
  changeable: bool
  # SETTINGS_VACATION_BASIS_OPEN_BALANCES, or UNKNOWN_ERROR with `error`.
  code: str | None = None
  error: BaseException | None = None


async def count_open_vacation_balances(session: AsyncSession, company_id: Any) -> int:
  """The company's OPEN employee_vacation_balances rows (checkVacationBasisChange's count query)."""
  async with session.begin_nested():
    return (
      await session.execute(
        text("SELECT count(*) FROM employee_vacation_balances WHERE company_id = :c AND status = 'open'"),
        {"c": company_id},
      )
    ).scalar_one()


async def check_vacation_basis_change(session: AsyncSession, company_id: Any) -> VacationBasisChangeCheck:
  """Whether the vacation-year basis (salary_vacation_year_basis) may move: not while OPEN vacation-ledger rows exist
  (they are keyed by vacation_year_start). A failed check fails closed, whatever it failed with (the TS caught any
  error of the count)."""
  try:
    open_rows = await count_open_vacation_balances(session, company_id)
  except Exception as e:  # fail closed on any failure, as the TS catch did
    return VacationBasisChangeCheck(changeable=False, code="UNKNOWN_ERROR", error=e)
  if open_rows > 0:
    return VacationBasisChangeCheck(changeable=False, code="SETTINGS_VACATION_BASIS_OPEN_BALANCES")
  return VacationBasisChangeCheck(changeable=True)


def _table() -> Any:
  return CompanySettings.__table__


async def read_settings_row(session: AsyncSession, company_id: Any) -> dict[str, Any] | None:
  """The company_settings row (every column), or None."""
  table = _table()
  row = (await session.execute(select(table).where(table.c.company_id == company_id))).mappings().one_or_none()
  return dict(row) if row is not None else None


async def with_entity_type_fallback(session: AsyncSession, company_id: Any, row: dict[str, Any]) -> dict[str, Any]:
  """Legacy rows may carry a null company_settings.entity_type; the company row is the source of truth then."""
  if row.get("entity_type"):
    return row
  try:
    async with session.begin_nested():
      entity_type = (await session.execute(text("SELECT entity_type FROM companies WHERE id = :c"), {"c": company_id})).scalar_one_or_none()
  except SQLAlchemyError:
    entity_type = None
  return {**row, "entity_type": entity_type} if entity_type else row


def _lock_warnings(old_settings: dict[str, Any] | None, body: dict[str, Any]) -> list[dict[str, str]]:
  """Moving bookkeeping_locked_through earlier (or clearing it) reopens closed dates: allowed, and said."""
  if "bookkeeping_locked_through" not in body:
    return []
  before = (old_settings or {}).get("bookkeeping_locked_through")
  before = before.isoformat() if hasattr(before, "isoformat") else before
  after = body["bookkeeping_locked_through"]
  after = after.isoformat() if hasattr(after, "isoformat") else after
  if before is None or (after is not None and after >= before):
    return []
  if after is None:
    return [
      {
        "code": "BOOKKEEPING_LOCK_MOVED_BACKWARDS",
        "message_sv": f"Bokföringslåset (låst till och med {before}) togs bort: tidigare låsta datum kan ändras igen.",
        "message_en": f"The bookkeeping lock (locked through {before}) was removed: previously locked dates are writable again.",
      }
    ]
  return [
    {
      "code": "BOOKKEEPING_LOCK_MOVED_BACKWARDS",
      "message_sv": f"Bokföringslåset flyttades bakåt från {before} till {after}: datumen däremellan kan ändras igen.",
      "message_en": f"The bookkeeping lock moved back from {before} to {after}: the dates in between are writable again.",
    }
  ]


def _value_text(value: Any) -> Any:
  """A date column's value as the ISO text PostgREST carried."""
  return value.isoformat() if hasattr(value, "isoformat") else value


def _reopened_filed_vat_warnings(periods: list[dict[str, Any]]) -> list[dict[str, str]]:
  """reopenedFiledVatWarnings: a lock date move reopened filed momsdeklaration periods: book the correction and file
  again."""
  if not periods:
    return []
  names = ", ".join(str(p["tax_period"]) for p in periods)
  return [
    {
      "code": "BOOKKEEPING_LOCK_REOPENED_FILED_VAT",
      "message_sv": f"Deklarerade momsperioder öppnades igen ({names}). Bokför rättelsen och lämna en rättad momsdeklaration för perioden.",
      "message_en": f"Filed VAT periods were reopened ({names}). Book the correction and file a corrected VAT return for the period.",
    }
  ]


def _dimension_codes_imported_warning(count: int) -> dict[str, str]:
  return {
    "code": "DIMENSION_CODES_IMPORTED",
    "message_sv": f"{count} dimensionskoder som redan fanns på verifikationsrader lades in i registret som arkiverade värden.",
    "message_en": f"{count} dimension codes already on journal lines were added to the registry as archived values.",
  }


DIMENSION_CODES_IMPORT_FAILED = {
  "code": "DIMENSION_CODES_IMPORT_FAILED",
  "message_sv": (
    "Dimensionerna slogs på, men koderna som redan finns på verifikationsrader kunde inte läggas in i registret. "  # noqa: ISC002
    "Slå av och på dimensionerna igen för att försöka på nytt."
  ),
  "message_en": (
    "Dimensions were turned on, but the codes already on journal lines could not be added to the registry. Turn dimensions off and on again to retry."
  ),
}


def _db_values(payload: dict[str, Any]) -> dict[str, Any]:
  """The payload with ISO date text as dates for the date columns (PostgREST cast the JSON text itself)."""
  table = _table()
  out: dict[str, Any] = {}
  for key, value in payload.items():
    if isinstance(value, str) and isinstance(table.c[key].type, Date):
      out[key] = date.fromisoformat(value)
    else:
      out[key] = value
  return out


def _get(value: Any, name: str) -> Any:
  return value.get(name) if isinstance(value, dict) else getattr(value, name, None)


def _truthy(value: Any) -> bool:
  """JS truthiness for a settings value (None, False, 0, '' are falsy)."""
  return bool(value)


async def update_company_settings(
  session: AsyncSession,
  company_id: Any,
  user_id: Any,
  log: Any,
  changes: dict[str, Any],
  *,
  dry_run: bool = False,
  admin_verified: bool = False,
  via: LockDateChangeVia | None = None,
  find_reopened_filed_vat_periods: ReopenedFiledVatLookup | None = None,
  refuse_reopening_filed_vat: bool = False,
) -> SettingsOutcome:
  """Save these settings (the validated settings body's supplied keys: absent keys are left alone, an explicit None
  clears). Answers ok with data {settings, deadlines_regenerated, dimension_codes_imported, reminders_turned_off} (or
  a dry-run preview), or a refusal code.

  `via` is the door the save came through; `find_reopened_filed_vat_periods` (filedVatPeriodsReopenedBy) names the
  filed momsdeklaration periods a lock date move reopens, which `refuse_reopening_filed_vat` refuses
  (BOOKKEEPING_LOCK_REOPENS_FILED_VAT) and an acknowledged move is warned about. These options and
  reminders_turned_off are the pin's, ported ahead of tenancy.delta.07 for the settings route (tenancy.delta.02); a
  door that passes no lookup keeps the previous pin's behavior."""
  body = dict(changes)

  # The stored row: the fallback for every cross-field rule, and the "before" side of a dry-run preview.
  try:
    async with session.begin_nested():
      old_settings = await read_settings_row(session, company_id)
  except SQLAlchemyError as e:
    log.error("failed to read company settings before update", error=repr(e))  # noqa: TRY400 - logged as the TS log.error did
    return SettingsOutcome(ok=False, code="UNKNOWN_ERROR", error=e)
  old = old_settings or {}

  changes_recipients = any(k in body for k in _RECIPIENT_FIELDS)
  changes_payment = any(k in body for k in _PAYMENT_FIELDS)
  if not admin_verified or changes_recipients or changes_payment:
    denied = await operations.require_company_admin(
      session, user_id, company_id, "Bara företagets ägare eller en administratör kan ändra företagsinställningarna."
    )
    if denied is not None:
      return SettingsOutcome(
        ok=False, code=_get(denied, "code"), message_sv=_get(denied, "messageSv") or _get(denied, "message_sv"), details=_get(denied, "details")
      )

  def first(key: str, default: int) -> Any:
    if body.get(key) is not None:
      return body[key]
    if old.get(key) is not None:
      return old[key]
    return default

  reminder_days = [first("reminder_days_level_1", 15), first("reminder_days_level_2", 30), first("reminder_days_level_3", 45)]
  if not (reminder_days[0] < reminder_days[1] < reminder_days[2]):
    return _refuse("SETTINGS_REMINDER_DAYS_ORDER")

  # org_number is a legal identifier once onboarding is complete; company_name stays editable.
  if old.get("onboarding_complete") is True:
    body.pop("org_number", None)

  # BFL 3 kap.: a form whose fiscal year is locked to the calendar year starts in January.
  effective_entity_type = body.get("entity_type") or old.get("entity_type")
  effective_fy_start = body["fiscal_year_start_month"] if body.get("fiscal_year_start_month") is not None else old.get("fiscal_year_start_month")
  if (
    is_entity_type(effective_entity_type) and fiscal_year_locked_to_calendar(effective_entity_type) and _truthy(effective_fy_start) and effective_fy_start != 1
  ):
    return _refuse("SETTINGS_EF_CALENDAR_YEAR")

  # Share capital is all-or-nothing (the antal aktier/kvotvärde note needs both; a DB pair constraint backs it).
  if "aktiekapital" in body or "antal_aktier" in body:
    effective_aktiekapital = body["aktiekapital"] if "aktiekapital" in body else old.get("aktiekapital")
    effective_antal = body["antal_aktier"] if "antal_aktier" in body else old.get("antal_aktier")
    if (effective_aktiekapital is None) != (effective_antal is None):
      return _refuse("SETTINGS_SHARE_CAPITAL_PAIR")

  if "salary_vacation_year_basis" in body and body["salary_vacation_year_basis"] != old.get("salary_vacation_year_basis"):
    basis = await check_vacation_basis_change(session, company_id)
    if not basis.changeable:
      # Fail closed: a failed check must not let the basis change through.
      if basis.code == "UNKNOWN_ERROR":
        return SettingsOutcome(ok=False, code="UNKNOWN_ERROR", error=basis.error)
      return _refuse(basis.code or "UNKNOWN_ERROR")

  # VAT coherence rewrites (same rule as the 20260717070000 migration and the tax settings form).
  if body.get("vat_registered") is False:
    body["vat_taxable_base_over_40m"] = False
    body["vat_has_eu_trade"] = False
    body["periodisk_sammanstallning_enabled"] = False
  if body.get("vat_has_eu_trade") is False:
    body["periodisk_sammanstallning_enabled"] = False
  # Seasonal registration is a mode of being a registered employer.
  if body.get("employer_registered") is False:
    body["employer_seasonal"] = False
  # Deferred booking is accrual-only: kontantmetoden books on payment.
  if body.get("accounting_method") == "cash":
    body["defer_invoice_booking"] = False

  # Each cross-field check runs only when the request touches a field of its group; an explicit None counts as
  # touched (it clears the value, so it must not fall back to the stored one).
  effective_vat_registered = body["vat_registered"] if body.get("vat_registered") is not None else old.get("vat_registered")
  effective_moms_period = body["moms_period"] if "moms_period" in body else old.get("moms_period")
  touches_completeness = any(k in body for k in ("vat_registered", "vat_number", "moms_period", "vat_has_eu_trade", "periodisk_sammanstallning_enabled"))
  if touches_completeness and effective_vat_registered is True:
    effective_vat_number = body["vat_number"] if "vat_number" in body else old.get("vat_number")
    if not effective_vat_number:
      return _refuse("SETTINGS_VAT_NUMBER_REQUIRED")
    if not effective_moms_period:
      return _refuse("SETTINGS_MOMS_PERIOD_REQUIRED")

  touches_40m = any(k in body for k in ("vat_registered", "vat_taxable_base_over_40m", "moms_period"))
  effective_40m = first("vat_taxable_base_over_40m", False)
  if touches_40m and _truthy(effective_vat_registered) and _truthy(effective_40m) and effective_moms_period != "monthly":
    return _refuse("SETTINGS_VAT_40M_REQUIRES_MONTHLY")

  touches_ps = any(k in body for k in ("periodisk_sammanstallning_enabled", "vat_registered", "vat_has_eu_trade"))
  effective_ps = first("periodisk_sammanstallning_enabled", False)
  effective_eu = first("vat_has_eu_trade", False)
  if touches_ps and _truthy(effective_ps) and (not _truthy(effective_vat_registered) or not _truthy(effective_eu)):
    return _refuse("SETTINGS_PS_REQUIRES_VAT_AND_EU_TRADE")

  # The filed momsdeklaration periods a lock date move reopens, worked out once for every door: each door refuses them
  # unacknowledged. A failed read fails closed.
  previous_lock_date = _value_text(old.get("bookkeeping_locked_through"))
  reopened_filed_vat_periods: list[dict[str, Any]] = []
  if "bookkeeping_locked_through" in body and find_reopened_filed_vat_periods is not None:
    try:
      next_lock_date = _value_text(body["bookkeeping_locked_through"])
      reopened_filed_vat_periods = await find_reopened_filed_vat_periods(session, company_id, previous_lock_date, next_lock_date)
    except PortStub:
      raise
    except Exception as e:
      log.error("filed VAT periods read failed before a lock date move", error=repr(e))  # noqa: TRY400 - logged as the TS log.error did
      return SettingsOutcome(ok=False, code="UNKNOWN_ERROR", error=e)
  if reopened_filed_vat_periods and refuse_reopening_filed_vat:
    names = ", ".join(str(p["tax_period"]) for p in reopened_filed_vat_periods)
    return _refuse(
      "BOOKKEEPING_LOCK_REOPENS_FILED_VAT",
      f"Låsdatumet skulle öppna momsperioder som redan är deklarerade ({names}). Bekräfta med acknowledge_filed_vat_periods om en rättelse ska bokföras där.",
      {"filed_periods": reopened_filed_vat_periods, "acknowledge_with": "acknowledge_filed_vat_periods"},
    )
  lock_move_warnings = [*_lock_warnings(old_settings, body), *_reopened_filed_vat_warnings(reopened_filed_vat_periods)]

  # The supplied keys of the payload (toUpdatePayload then suppliedChanges).
  payload = {k: body[k] for k in UPDATE_COLUMNS if k in body}

  tax_fields_in_body = tax_deadlines.has_tax_relevant_fields(body)

  async def count_system_deadlines() -> int:
    if tax_fields_in_body:
      return 0
    try:
      async with session.begin_nested():
        return (
          await session.execute(text("SELECT count(*) FROM deadlines WHERE company_id = :c AND source = 'system' AND deadline_type = 'tax'"), {"c": company_id})
        ).scalar_one()
    except SQLAlchemyError:
      # Fail safe: assume deadlines exist, so a transient failure never deletes and regenerates them.
      return 1

  turns_dimensions_on = body.get("dimensions_enabled") is True and old.get("dimensions_enabled") is not True

  if dry_run:
    if old_settings is None:
      return _refuse("NOT_FOUND", SETTINGS_NOT_FOUND, {"resource": "company_settings"})
    previous = {key: old_settings.get(key) for key in payload}
    will_regenerate = tax_deadlines.should_regenerate_tax_deadlines(tax_fields_in_body, await count_system_deadlines())
    return SettingsOutcome(
      ok=True,
      dry_run=True,
      preview={
        "changes": payload,
        "previous": previous,
        "proposed": {**old_settings, **payload},
        "deadlines_will_regenerate": will_regenerate,
        "dimension_codes_will_import": turns_dimensions_on,
        "warnings": lock_move_warnings,
      },
    )

  # Payment instructions live on cash_accounts: write them through FIRST, so a failure writes nothing.
  if changes_payment:
    try:
      await cash_accounts.propagate_legacy_payee_write(session, company_id, body)
    except Exception as e:
      log.error("failed to write payment instructions through to cash accounts", error=repr(e))  # noqa: TRY400 - logged as the TS log.error did
      return SettingsOutcome(ok=False, code="UNKNOWN_ERROR", error=e)

  table = _table()
  try:
    async with session.begin_nested():
      if payload:
        statement = update(table).where(table.c.company_id == company_id).values(**_db_values(payload)).returning(*table.c)
        row = (await session.execute(statement)).mappings().one_or_none()
      else:
        # Nothing supplied: PostgREST's empty update wrote nothing and returned the row.
        row = (await session.execute(select(table).where(table.c.company_id == company_id))).mappings().one_or_none()
  except SQLAlchemyError as e:
    return SettingsOutcome(ok=False, code="UNKNOWN_ERROR", error=e)
  if row is None:
    return _refuse("NOT_FOUND", SETTINGS_NOT_FOUND, {"resource": "company_settings"})
  data = dict(row)

  reminders_turned_off = old_settings is not None and old_settings.get("send_invoice_reminders") is True and data.get("send_invoice_reminders") is not True

  deadlines_regenerated = False
  if tax_deadlines.should_regenerate_tax_deadlines(tax_fields_in_body, await count_system_deadlines()):
    try:
      async with session.begin_nested():
        await tax_deadlines.regenerate_tax_deadlines_for_user(session, company_id, tax_deadlines.to_deadline_settings(data))
      deadlines_regenerated = True
      log.info("tax deadlines regenerated after settings change")
    except Exception as e:
      # A failed regeneration never fails the save.
      log.error("failed to regenerate tax deadlines", error=repr(e))  # noqa: TRY400 - logged as the TS log.error did

  warnings = list(lock_move_warnings)

  dimension_codes_imported: int | None = None
  if turns_dimensions_on:
    imported = await dimensions.import_existing_dimension_codes(session, company_id, log)
    if _get(imported, "ok") and not (_get(imported, "dry_run") or _get(imported, "dryRun")):
      created = _get(_get(imported, "data"), "created")
      dimension_codes_imported = created
      if created > 0:
        warnings.append(_dimension_codes_imported_warning(created))
    else:
      log.error(
        "registering the dimension codes already on journal lines failed",
        code="UNEXPECTED_DRY_RUN" if _get(imported, "ok") else _get(imported, "code"),
      )
      warnings.append(DIMENSION_CODES_IMPORT_FAILED)

  return SettingsOutcome(
    ok=True,
    data={
      "settings": data,
      "deadlines_regenerated": deadlines_regenerated,
      "dimension_codes_imported": dimension_codes_imported,
      "reminders_turned_off": reminders_turned_off,
    },
    warnings=warnings,
  )
