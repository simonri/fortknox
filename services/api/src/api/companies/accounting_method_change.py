"""When company_settings.accounting_method may change (port of src/lib/company/accounting-method-change.ts,
tenancy.api.06, ported early by tenancy.delta.07 for the settings save). One rule for every settings door, run by
update_company_settings.

What the method decides in the engine: whether issuing an invoice books it, and what the payment of an invoice WITHOUT
a verifikat of its own books. An invoice that has one is cleared against 1510 / 2440 under both methods, so a switch
never touches what is posted; the one row it treats differently is an open invoice with no verifikat of its own.

 - Any change is refused while an open customer or supplier invoice lacks its own verifikat (also in a year with
   nothing posted yet, and with no fiscal year at all).
 - Otherwise, while the current fiscal year has no posted verifikat, the change is free (the onboarding fix of a wrong
   choice).
 - It has posted verifikat: the change is allowed only as a correction of a setting that never matched how the
   company keeps its books. The caller states the reason (accounting_method_correction_reason). The method governs
   the year (BFL 5 kap. 2 § 3 st), and for VAT a move from faktureringsmetoden to bokslutsmetoden needs an application
   to Skatteverket first (ML 7 kap. 17 §): the reason says that the setting, not the company's method, was wrong.

A correction is recorded in audit_log as GUARD_BYPASSED (guard accounting_method_mid_year) with who, when and the
reason, next to the company_settings trigger's own row with the old and new value, so the behandlingshistorik shows
both (BFNAR 2013:2 p. 9.16). Verifikat the year already holds from the invoice flows stay as they are; a warning names
them for review.
"""

import json
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Final, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.dates import today_iso_stockholm
from api.common.js_json import js_number
from api.common.zod import js_trim

# audit_log.new_state.guard of a recorded correction; behandlingshistorik renders it.
ACCOUNTING_METHOD_MID_YEAR_GUARD: Final = "accounting_method_mid_year"

# The settings-body field that carries the reason for a correction.
ACCOUNTING_METHOD_CORRECTION_REASON_FIELD: Final = "accounting_method_correction_reason"

# Open customer invoices: lib/bookkeeping/matchable-statuses.ts OWED_INVOICE_STATUSES (bookkeeping's), and not a credit
# note (lib/bookkeeping/credit-note-state.ts excludeCreditNotes: credited_invoice_id IS NULL AND total >= 0).
_OWED_INVOICE_STATUSES = ("sent", "overdue", "partially_paid")

# Open supplier invoices: registered and still owed.
_OPEN_SUPPLIER_INVOICE_STATUSES = ("registered", "approved", "overdue", "disputed", "partially_paid")

# Verifikat whose date the method chose: an invoice booked at issue or at registration (faktureringsmetoden), or at
# payment (kontantmetoden).
_METHOD_TIMED_SOURCE_TYPES = ("invoice_created", "supplier_invoice_registered", "invoice_cash_payment", "supplier_invoice_cash_payment")

# Voucher labels a review warning names before it says "and N more".
_LISTED_ENTRIES = 10

_METHOD_NAME_SV = {"accrual": "faktureringsmetoden", "cash": "kontantmetoden"}
_METHOD_NAME_EN = {"accrual": "the accrual method", "cash": "the cash method"}


@dataclass(frozen=True, slots=True)
class AccountingMethodCorrection:
  from_method: str
  to: str
  reason: str
  fiscal_period_id: str
  fiscal_year: str | None
  posted_entries: int
  method_timed_entries: int

  def to_json(self) -> dict[str, Any]:
    return {
      "from": self.from_method,
      "to": self.to,
      "reason": self.reason,
      "fiscal_period_id": self.fiscal_period_id,
      "fiscal_year": self.fiscal_year,
      "posted_entries": self.posted_entries,
      "method_timed_entries": self.method_timed_entries,
    }


@dataclass(frozen=True, slots=True)
class AccountingMethodRefusal:
  """The refused save's outcome: a registry `code` (with `message_sv` and `details`), or UNKNOWN_ERROR with `error`."""

  code: str
  message_sv: str | None = None
  details: dict[str, Any] | None = None
  error: BaseException | None = None


@dataclass(frozen=True, slots=True)
class AccountingMethodChangeCheck:
  kind: Literal["free", "correction", "refused"]
  correction: AccountingMethodCorrection | None = None
  warnings: list[dict[str, str]] = field(default_factory=list)
  outcome: AccountingMethodRefusal | None = None


def _failed(error: BaseException) -> AccountingMethodChangeCheck:
  return AccountingMethodChangeCheck(kind="refused", outcome=AccountingMethodRefusal(code="UNKNOWN_ERROR", error=error))


async def check_accounting_method_change(
  session: AsyncSession, company_id: UUID | str, *, stored: str | None, requested: str | None, reason: str | None
) -> AccountingMethodChangeCheck:
  """Whether the save may set accounting_method to `requested`. Reads only; every failed read fails closed."""
  if requested is None:
    return AccountingMethodChangeCheck(kind="free")
  from_method = stored if stored is not None else "accrual"
  if from_method == requested:
    return AccountingMethodChangeCheck(kind="free")

  params: dict[str, Any] = {"c": str(company_id), "today": date.fromisoformat(today_iso_stockholm())}
  try:
    async with session.begin_nested():
      period = (
        await session.execute(
          text("""
            SELECT id, name FROM fiscal_periods
            WHERE company_id = CAST(:c AS uuid) AND period_start <= CAST(:today AS date) AND period_end >= CAST(:today AS date)
          """),
          params,
        )
      ).one_or_none()
  except SQLAlchemyError as e:
    return _failed(e)
  fiscal_period_id = str(period.id) if period is not None else None
  fiscal_year: str | None = period.name if period is not None else None

  # Every switch, free or corrected: an open invoice without a verifikat of its own is the one row the method books
  # differently at payment.
  try:
    async with session.begin_nested():
      open_invoices = (
        await session.execute(
          text("""
            SELECT count(*) FROM invoices
            WHERE company_id = CAST(:c AS uuid) AND document_type = 'invoice' AND status = ANY(CAST(:statuses AS text[]))
              AND journal_entry_id IS NULL AND credited_invoice_id IS NULL AND total >= 0
          """),
          {**params, "statuses": list(_OWED_INVOICE_STATUSES)},
        )
      ).scalar_one()
      open_supplier_invoices = (
        await session.execute(
          text("""
            SELECT count(*) FROM supplier_invoices
            WHERE company_id = CAST(:c AS uuid) AND is_credit_note = false AND status = ANY(CAST(:statuses AS text[]))
              AND registration_journal_entry_id IS NULL
          """),
          {**params, "statuses": list(_OPEN_SUPPLIER_INVOICE_STATUSES)},
        )
      ).scalar_one()
  except SQLAlchemyError as e:
    return _failed(e)
  if open_invoices + open_supplier_invoices > 0:
    return AccountingMethodChangeCheck(
      kind="refused",
      outcome=AccountingMethodRefusal(
        code="ACCOUNTING_METHOD_CHANGE_OPEN_INVOICES",
        details={
          "fiscal_period_id": fiscal_period_id,
          "fiscal_year": fiscal_year,
          "open_invoices_without_verifikat": open_invoices,
          "open_supplier_invoices_without_verifikat": open_supplier_invoices,
        },
        message_sv=(
          f"Bokföringsmetoden kan inte bytas nu: {open_invoices} kundfakturor och {open_supplier_invoices} leverantörsfakturor "
          + "är obetalda utan egen verifikation, "
          + "och bytet skulle bokföra dem två gånger eller inte alls när de betalas. Bokför dem eller koppla dem till sin verifikation först."
        ),
      ),
    )

  if not fiscal_period_id:
    return AccountingMethodChangeCheck(kind="free")
  params["p"] = fiscal_period_id
  try:
    async with session.begin_nested():
      posted = (
        await session.execute(
          text("SELECT count(*) FROM journal_entries WHERE company_id = CAST(:c AS uuid) AND fiscal_period_id = CAST(:p AS uuid) AND status = 'posted'"),
          params,
        )
      ).scalar_one()
  except SQLAlchemyError as e:
    return _failed(e)
  if not posted:
    return AccountingMethodChangeCheck(kind="free")

  stated = js_trim(reason) if reason is not None else ""
  if not stated:
    return AccountingMethodChangeCheck(
      kind="refused",
      outcome=AccountingMethodRefusal(
        code="ACCOUNTING_METHOD_CHANGE_MID_YEAR",
        details={
          "fiscal_period_id": fiscal_period_id,
          "fiscal_year": fiscal_year,
          "posted_entries": posted,
          "correctable_with": ACCOUNTING_METHOD_CORRECTION_REASON_FIELD,
        },
        message_sv=(
          f"Bokföringsmetoden kan inte bytas mitt i räkenskapsåret {'null' if fiscal_year is None else fiscal_year}: "
          + f"det finns {posted} bokförda verifikationer. "
          + "Byt inför nästa räkenskapsår, eller ange skälet om inställningen var fel från början (rättelse)."
        ),
      ),
    )

  timed_filter = """
    FROM journal_entries
    WHERE company_id = CAST(:c AS uuid) AND fiscal_period_id = CAST(:p AS uuid) AND status = 'posted'
      AND source_type = ANY(CAST(:sources AS text[]))
  """
  timed_params = {**params, "sources": list(_METHOD_TIMED_SOURCE_TYPES), "limit": _LISTED_ENTRIES}
  try:
    async with session.begin_nested():
      timed = (
        (
          await session.execute(
            text(f"SELECT voucher_series, voucher_number {timed_filter} ORDER BY voucher_series, voucher_number LIMIT :limit"), timed_params
          )
        )
        .mappings()
        .all()
      )
      method_timed = (await session.execute(text(f"SELECT count(*) {timed_filter}"), timed_params)).scalar_one()
  except SQLAlchemyError as e:
    return _failed(e)

  warnings: list[dict[str, str]] = []
  if method_timed > 0:
    labels = [format_voucher(row) for row in timed]
    more = method_timed - len(labels)
    listed = ", ".join(labels) + (f" (+{js_number(more)})" if more > 0 else "")
    from_sv = _METHOD_NAME_SV.get(from_method, from_method)
    to_sv = _METHOD_NAME_SV.get(requested, requested)
    from_en = _METHOD_NAME_EN.get(from_method, from_method)
    to_en = _METHOD_NAME_EN.get(requested, requested)
    warnings.append(
      {
        "code": "ACCOUNTING_METHOD_CORRECTED_REVIEW_ENTRIES",
        "message_sv": f"{method_timed} verifikationer i räkenskapsåret bokfördes av fakturaflödet enligt {from_sv} ({listed}). "
        + f"De ändras inte: stäm av dem mot {to_sv} och rätta med storno vid behov.",
        "message_en": f"{method_timed} vouchers in the fiscal year were booked by the invoice flows under {from_en} ({listed}). "
        + f"They stay as they are: review them against {to_en} and correct with a storno where needed.",
      }
    )

  return AccountingMethodChangeCheck(
    kind="correction",
    correction=AccountingMethodCorrection(
      from_method=from_method,
      to=requested,
      reason=stated,
      fiscal_period_id=fiscal_period_id,
      fiscal_year=fiscal_year,
      posted_entries=posted,
      method_timed_entries=method_timed,
    ),
    warnings=warnings,
  )


NOT_RECORDED: Final = {
  "code": "ACCOUNTING_METHOD_CORRECTION_NOT_RECORDED",
  "message_sv": "Bokföringsmetoden rättades, men skälet kunde inte sparas i behandlingshistoriken. Ändringen i sig syns där.",
  "message_en": "The accounting method was corrected, but the reason could not be saved to the processing history. The change itself is recorded there.",
}


async def record_accounting_method_correction(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str | None,
  log: Any,
  correction: AccountingMethodCorrection,
  settings_row_id: UUID | str | None,
  *,
  pending_operation_id: str | None = None,
) -> dict[str, str] | None:
  """Write the correction to audit_log after the settings row was saved. Never raises: the settings change is already
  made and the trigger has recorded it, so a failed write is logged and answered as a warning."""
  new_state = {"guard": ACCOUNTING_METHOD_MID_YEAR_GUARD, **correction.to_json(), "pending_operation_id": pending_operation_id}
  fiscal_year = "null" if correction.fiscal_year is None else correction.fiscal_year
  try:
    async with session.begin_nested():
      await session.execute(
        text("""
          INSERT INTO audit_log (user_id, company_id, action, table_name, record_id, actor_type, old_state, new_state, description)
          VALUES (CAST(:u AS uuid), CAST(:c AS uuid), 'GUARD_BYPASSED', 'company_settings', CAST(:r AS uuid), 'user',
                  CAST(:old AS jsonb), CAST(:new AS jsonb), :d)
        """),
        {
          "u": str(user_id) if user_id is not None else None,
          "c": str(company_id),
          "r": str(settings_row_id) if settings_row_id is not None else None,
          "old": json.dumps({"accounting_method": correction.from_method}),
          "new": json.dumps(new_state),
          "d": (
            f"Accounting method corrected mid-year from {correction.from_method} to {correction.to} "
            + f"(fiscal year {fiscal_year}, {correction.posted_entries} posted vouchers)"
          ),
        },
      )
  except Exception as err:  # never raises, as the TS caught everything
    log.error("audit_log insert failed for an accounting method correction", error=repr(err))  # noqa: TRY400 - logged as the TS log.error did
    return NOT_RECORDED
  return None
