"""Booking a bank transaction by category: the one implementation behind every categorize door (port of
src/lib/transactions/categorize-core.ts at the f55bc8614 pin, banking.delta.17).

categorize_transaction is the service; the doors only parse their input and render its outcome: the dashboard and v1
categorize routes, the approval executor commitCategorizeTransaction and the bulk-book-inbox driver below (through
categorize_matched_transaction, which keeps the executor's result shape), and the MCP tool
gnubok_categorize_transaction, whose staging preview is the service's dry run. A dry run runs every read-only check the
booking runs and answers with the lines it would post, so a preview that passes is one the booking accepts.

"Booking an underlag" in the Dokumentinkorgen is categorizing the bank transaction it is matched to: the propagation step
attaches the underlag to the new verifikation (BFL 7 kap) and stamps the inbox item resolved.

Journal entry lines are always SEK (BFL 5 kap 2§) while transaction.amount is in transaction.currency: the SEK resolution
happens inside the mapping builders and build_transaction_entry_lines, never off the raw amount.

Outcomes are dicts with the TS keys: `{ok: True, dryRun: True, preview}`, `{ok: True, dryRun: False, booked}` or a refusal
`{ok: False, code, details?, message?: {sv, en?}, cause?, transaction?}` (a structured-error registry code with the details
a client branches on). A refusal's texts are Accounted's, verbatim: they reach people through every door.
"""

import calendar
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, NotRequired, TypedDict
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.account_override import apply_account_override
from api.accounts.account_validation import collect_mapping_result_accounts, find_unresolvable_accounts
from api.agent.service import (
  booked_totals,
  duplicate_check,
  load_entry_lines,
  passed,
  record_inbox_decision,
  refuse_when_pair_booked,
  snapshot_inbox_extraction,
  warned,
)
from api.agent.suggestion_log.record import final_from_categorize, record_decisions, snapshot_suggestions
from api.bookkeeping.actor_context import get_actor, run_with_actor
from api.bookkeeping.bank_leg import learnable_bank_pair
from api.bookkeeping.booking_review_check import is_person_review, match_booking_of_rows
from api.bookkeeping.booking_templates import (
  build_mapping_result_from_template,
  get_template_by_id,
  template_skattekonto_account_for,
  validate_template_for_entity,
)
from api.bookkeeping.cancel_orphaned_entry import reverse_orphaned_journal_entry
from api.bookkeeping.cash_account_busy import is_cash_account_busy, retry_while_cash_account_busy
from api.bookkeeping.category_mapping import build_mapping_result_from_category
from api.bookkeeping.chart_vat_treatments import ChartVatTreatmentsLoader, chart_vat_treatments_loader
from api.bookkeeping.counterparty_templates import (
  build_mapping_result_from_counterparty_template,
  load_counterparty_template_match,
  moms_kind_of_template,
  moms_kind_of_treatment,
  reviews_unknown_vat,
  upsert_counterparty_template,
)
from api.bookkeeping.feed_row_coverage import covered_day_message, covered_feed_rows
from api.bookkeeping.mapping_engine import apply_settlement_account, save_user_mapping_rule
from api.bookkeeping.period_service import insert_fiscal_year_after
from api.bookkeeping.rc_basis_reconcile import reconcile_rc_basis_with_cost_lines, reverse_charge_boxes_booked, reverse_charge_cost_accounts
from api.bookkeeping.rows import pg_error_message, pg_row
from api.bookkeeping.service import (
  AccountsNotInChartError,
  BookingReviewLimitError,
  BookingReviewRequiredError,
  TransactionLinesNotBalancedError,
  TransactionMissingSekValueError,
  UnattendedCommitLimitExceededError,
  is_bookkeeping_error,
  link_basis_columns,
)
from api.bookkeeping.settlement_account import resolve_settlement_account
from api.bookkeeping.skatteverket_payment import is_skatteverket_payment
from api.bookkeeping.suggest_fiscal_period import missing_fiscal_years, scheduled_fiscal_year
from api.bookkeeping.transaction_entries import build_transaction_entry_lines, create_transaction_journal_entry
from api.bookkeeping.unattended_ceiling import debit_total, unattended_ceiling_refusal
from api.bookkeeping.vat_amount_override import apply_vat_amount_override
from api.bookkeeping.vat_entries import REVERSE_CHARGE_TREATMENT_KINDS, is_reverse_charge_basis_account, reverse_charge_kind_ruta
from api.bookkeeping.voucher_line_vat_code import reverse_charge_account_conflict
from api.cash_accounts.load_card_ledgers import load_card_ledgers, needs_card_ledgers
from api.cash_accounts.service import guard_counter_legs
from api.common.composition.open_invoices import OPEN_INVOICES
from api.common.error_messages import get_error_message
from api.common.errors import get_structured_error
from api.common.format import intl_decimal
from api.common.js_error import error_message, js_str
from api.common.structured_errors import get_error_entry
from api.common.zod import js_trim
from api.companies.company_helpers import fiscal_year_start_month_for
from api.companies.entity_type import resolve_company_entity_type
from api.documents.channel_context_notes import render_channel_context_notes
from api.documents.core_receipt_matcher import amount_agrees_for_match
from api.events.bus import event_bus
from api.events.types import TransactionCategorized, event
from api.money import to_double
from api.public_v1 import service as public_v1
from api.reconciliation.voucher_bank_link import link_other_account_rows
from api.transactions import booking_duplicate, skattekonto_tax_double
from api.transactions.booking_duplicate_guard import run_booking_duplicate_guard, run_skattekonto_tax_guard
from api.transactions.direct_booking import review_reason
from api.transactions.inbox_underlag import propagate_underlag_for_booked_transaction
from api.transactions.invoice_match_side import invoice_match_side
from api.transactions.is_booked import assert_transaction_bookable
from api.vat.reverse_charge_box import (
  FOREIGN_SELLER_VAT_FLAG,
  confirmed_abroad_region,
  is_reverse_charge_goods,
  purchase_seller_region,
  reverse_charge_box_ask,
  reverse_charge_box_for,
  seller_charged_vat,
  seller_vat_on_reverse_charge,
  seller_vat_refusal_message,
)
from api.vat.seller_country import SellerIdentity, SellerRegion, swedish_vat_number_abroad

log = structlog.get_logger("transactions/categorize-core")

_ORPHAN_REVERSAL_NOTE = "Kategoriseringsverifikation utan transaktionskoppling; automatisk storno misslyckades. Manuell avstämning krävs."


# ── The service's contract ───────────────────────────────────────────────────────────────────────────────────────


class CategorizeInput(TypedDict, total=False):
  """What to book: the fields of CategorizeTransactionSchema (the dashboard and v1 body), plus the ones only the agent
  doors send (allow_duplicate, confirm_foreign_seller_vat, notes)."""

  is_business: bool
  category: str | None
  template_id: str | None
  counterparty_template_id: str | None
  vat_treatment: str | None
  # Basis box of a reverse-charge purchase (ruta 20/21/22). Omitted: read off the underlag at an agent or API door
  # (reverse_charge_box_param), EU services at the dashboard, whose review shows the box.
  reverse_charge_kind: str | None
  # The underlag's actual VAT when it differs from rate x belopp (e.g. dricks).
  vat_amount: Any
  # Business-side account replacing the category's (apply_account_override).
  account_override: str | None
  # Bag for the business lines of the verifikat; wins over a learned template bag.
  dimensions: dict[str, str] | None
  user_description: str | None
  # The inbox item the booking started from: matched to the row, then its underlag propagated.
  inbox_item_id: str | None
  # The suggestion the booking started from, for suggestion_log.
  proposal_id: str | None
  # The dashboard's word on whether the person saw the booking's review: False for the row's one click, booked only when
  # the direct-booking policy lets proposal_id through (one_click_refusal); True from Granska bokföring; omitted by every
  # other door.
  review_shown: bool | None
  confirm_no_match: bool | None
  force: bool | None
  expected_duplicate_transaction_id: str | None
  expected_duplicate_journal_entry_id: str | None
  # Agent doors: book over a detected possible duplicate without naming it. The dismissal is recorded all the same.
  allow_duplicate: bool | None
  # The caller's word that the VAT the underlag shows is foreign VAT the seller charged in error (crm#1765): a reverse
  # charge is then booked on the whole amount paid. Never honoured when the document names a Swedish seller.
  confirm_foreign_seller_vat: bool | None
  # Audit text appended to the verifikat description (agent and bulk doors).
  notes: str | None


class CategorizeCoreResult(TypedDict, total=False):
  """Structurally commit.ts's ExecutorResult. `errorCode` is the structured-error registry code for `error`; commit.ts
  surfaces it as CommitResult.code and persists it in result_data.error_code. `checks`, on a booking: the guards it ran
  (never persisted in result_data; the bulk-inbox driver records them)."""

  data: dict[str, Any]
  error: str
  errorCode: str
  status: int
  checks: list[dict[str, Any]]


class CategorizeMatchedTransactionOpts(TypedDict, total=False):
  """The staged categorize_transaction. expectedDuplicateJournalEntryId: the approver looked at the detected candidate in
  the app and books anyway, a force bound to that verifikat. reverseChargeBoxParam: the door parameter the staging caller
  named reverseChargeKind with; the approval then holds that box against a cost account that reports another ruta 20-24
  itself, as the staging did. Absent for a box read off the underlag: the account's own box decides."""

  category: str
  vatTreatment: str | None
  reverseChargeKind: str | None
  vatAmount: Any
  notes: str | None
  allowDuplicate: bool | None
  confirmForeignSellerVat: bool | None
  expectedDuplicateJournalEntryId: str | None
  dimensions: dict[str, str] | None
  accountOverride: str | None
  loadChart: ChartVatTreatmentsLoader | None
  proposalId: str | None
  # A bulk door: the person books without seeing this booking's review.
  withoutReview: bool
  reverseChargeBoxParam: str | None


def currency_counter_legs_note(legs: Sequence[Mapping[str, Any]]) -> str | None:
  """currencyCounterLegsNote: what the approver and the agent are told about counter legs on a cash account kept in
  another currency, in Swedish as the staged operation's other notes; None when there are none."""
  if not legs:
    return None
  return " ".join(
    f"Konto {leg['account_number']} förs i {leg['currency']}, men raden på kontot bokförs bara i kronor. "
    + f"Koppla kontots egen transaktion i {leg['currency']} till verifikatet när den finns: då räknas raden i {leg['currency']} "
    + "och kontot kan stämmas av."
    for leg in legs
  )


def _refuse(
  code: str,
  details: Mapping[str, Any] | None = None,
  *,
  message: Mapping[str, Any] | None = None,
  cause: BaseException | None = None,
  transaction: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  refusal: dict[str, Any] = {"ok": False, "code": code}
  if details is not None:
    refusal["details"] = dict(details)
  if message is not None:
    refusal["message"] = dict(message)
  if cause is not None:
    refusal["cause"] = cause
  if transaction is not None:
    refusal["transaction"] = transaction
  return refusal


def _resolve_final_category(input_: Mapping[str, Any]) -> str:
  """The category the row is stored with: a template's fallback, the category, or 'private'."""
  if not input_["is_business"]:
    return "private"
  template = get_template_by_id(input_["template_id"]) if input_.get("template_id") else None
  if template:
    return template["fallback_category"]
  return input_.get("category") or "uncategorized"


async def _maybe_single(session: AsyncSession, sql: str, params: dict[str, Any]) -> tuple[dict[str, Any] | None, DBAPIError | None]:
  """`.maybeSingle()`'s `{data, error}`."""
  try:
    async with session.begin_nested():
      row = (await session.execute(text(sql), params)).mappings().one_or_none()
  except DBAPIError as error:
    return None, error
  return (pg_row(row) if row else None), None


# ── Helper: duplicate-guard claim text ───────────────────────────────────────────────────────────────────────────


def _format_prose_amount(n: Any) -> str:
  """Swedish two-decimal amount for running prose ("11 500,00"): sv-SE grouping, magnitude only (direction is the
  bank line's own, and a minus sign in running Swedish prose reads as a typo)."""
  return intl_decimal(abs(float(n)), minimum_fraction_digits=2, maximum_fraction_digits=2)


def build_duplicate_booking_claim(dup: Mapping[str, Any], transaction_currency: str | None) -> str:
  """buildDuplicateBookingClaim: what the candidate verifikat already books on the bank account. Shared by the
  categorize refusal below and the MCP gnubok_categorize_transaction guard. `amount` None: a foreign sibling that
  matched exactly in its own currency with no stored rate, stated in that currency; verified: the candidate's SEK
  figure; unverified with a kr figure: the leg's own SEK amount, with no comparison possible against the target. A covering
  samlingsverifikat (issue #101) is not the same movement, so it gets its own claim: what it books on the account and how
  much of that no transaction is linked to."""
  covering = dup.get("covering")
  if covering:
    account = dup.get("account_number")
    return (
      f"är ett samlingsverifikat som bokför {_format_prose_amount(covering['booked'])} kr på {account if account is not None else 'kontot'} "
      + f"för en period som omfattar transaktionens dag, och {_format_prose_amount(covering['unlinked'])} kr av det är inte kopplat till någon transaktion"
    )
  if dup.get("amount") is None:
    in_currency = dup.get("amount_in_currency")
    return (
      f"bokför redan samma belopp ({_format_prose_amount(in_currency if in_currency is not None else 0)} {js_str(dup.get('currency'))}) på bankkontot, "
      + "men värdet i kronor kan inte fastställas eftersom växelkurs saknas"
    )
  if dup.get("amount_verified"):
    return f"bokför redan {_format_prose_amount(dup['amount'])} kr på bankkontot"
  return (
    f"bokför {_format_prose_amount(dup['amount'])} kr på bankkontot, och beloppen kunde inte jämföras: "
    + f"transaktionen är i {js_str(transaction_currency)} utan växelkurs, så vi kan inte avgöra om det är samma affärshändelse"
  )


def agent_duplicate_message(candidate: Mapping[str, Any], transaction_currency: str | None) -> str:
  """agentDuplicateMessage: the duplicate refusal as the agent doors word it: what the candidate already books, and the
  allow_duplicate they rerun with."""
  # Issue #50: the tax is already booked through the skattekonto; the fix is booking the bank line on the skattekonto
  # account, not linking it.
  if skattekonto_tax_double.is_skattekonto_tax_double(candidate):
    return skattekonto_tax_double.skattekonto_tax_double_agent_message(candidate)  # type: ignore[arg-type]
  voucher = f"verifikat {candidate['voucher_label']}" if candidate.get("voucher_label") else "en befintlig verifikation"
  claim = build_duplicate_booking_claim(candidate, transaction_currency)
  opening = f"Möjlig dubblettbokföring: {voucher} ({js_str(candidate.get('entry_date'))}) {claim}. "
  if candidate.get("covering"):
    # Issue #101: the row's day is already in a samlingsverifikat. Linking books the row through it; ignoring leaves it
    # out of the books.
    return (
      opening
      + "Transaktionen ingår troligen redan i det samlingsverifikatet: länka den till verifikationen "
      + "(gnubok_reconcile_match) eller ignorera den (gnubok_ignore_transaction) i stället för att bokföra den igen. "
      + "Om den verkligen inte ingår, kör om med allow_duplicate=true."
    )
  return (
    opening
    + "Den här affärshändelsen ser redan ut att vara bokförd: länka transaktionen till den befintliga "
    + "verifikationen i stället för att bokföra den igen. Om banktransaktionen verkligen är en separat "
    + "affärshändelse, kör om med allow_duplicate=true."
  )


# ── Helper: ensure a fiscal period covers the date ──────────────────────────────────────────────────────────────

# More years than this between a date and the last recorded year is a mistyped date, not bookkeeping left undone: BFL
# keeps seven.
_MAX_CHAINED_FISCAL_YEARS = 10


def fiscal_period_for_date(tx_date: str, fiscal_year_start_month: int) -> dict[str, str]:
  """The categorize route's räkenskapsår for a date (its own copy of the lines ensureFiscalPeriod had before f55bc8614): the
  start year (the date's year, or the one before when a broken year has not started yet), the first day of the start
  month, the last day of the month before it a year on (12 for a calendar year, leap Februaries included), and the
  name 'Räkenskapsår YYYY' or 'Räkenskapsår YYYY/YYYY'. Pinned by tests/parity/banking/test_parity_fiscal_period.py."""
  tx_year, tx_month = int(tx_date[0:4]), int(tx_date[5:7])
  if fiscal_year_start_month == 1 or tx_month >= fiscal_year_start_month:
    start_year = tx_year
  else:
    start_year = tx_year - 1
  end_year = start_year if fiscal_year_start_month == 1 else start_year + 1
  end_month = 12 if fiscal_year_start_month == 1 else fiscal_year_start_month - 1
  last_day = calendar.monthrange(end_year, end_month)[1]
  return {
    "period_start": f"{start_year}-{fiscal_year_start_month:02d}-01",
    "period_end": f"{end_year}-{end_month:02d}-{last_day:02d}",
    "name": f"Räkenskapsår {start_year}" if fiscal_year_start_month == 1 else f"Räkenskapsår {start_year}/{end_year}",
  }


async def ensure_fiscal_period(session: AsyncSession, user_id: UUID | str, company_id: UUID | str, tx_date: str, fiscal_year_start_month: int = 1) -> bool:
  """ensureFiscalPeriod: True when a period covers the date once this returns, or when nothing may be created for it: a
  date before the company's first period (#1825: never mint a pre-registration year; the pre-FY clamp in
  create_transaction_journal_entry books it on the first year's first day) or in a closed year (the booking meets its
  lock). Otherwise the missing räkenskapsår are chained from the recorded ones; fiscal_year_start_month only fills what
  nothing records. False when the date is too far ahead or a year could not be created."""
  try:
    async with session.begin_nested():
      existing = (
        await session.execute(
          text(
            """SELECT id FROM fiscal_periods
               WHERE company_id = :c AND period_start <= CAST(CAST(:d AS text) AS date) AND period_end >= CAST(CAST(:d AS text) AS date)
                 AND is_closed = false LIMIT 1"""
          ),
          {"c": company_id, "d": tx_date},
        )
      ).all()
  except DBAPIError:
    existing = []
  if existing:
    return True

  try:
    async with session.begin_nested():
      rows = (
        (await session.execute(text("SELECT id, period_start, period_end FROM fiscal_periods WHERE company_id = :c ORDER BY period_start"), {"c": company_id}))
        .mappings()
        .all()
      )
  except DBAPIError as error:
    log.error("Failed to read fiscal periods:", error=pg_error_message(error))  # noqa: TRY400 - logged as the TS log.error did
    return False
  recorded = [pg_row(row) for row in rows]

  if recorded and tx_date < recorded[0]["period_start"]:
    return True
  if any(year["period_start"] <= tx_date <= year["period_end"] for year in recorded):
    return True

  # A hole wider than a year fills from its left edge, up to the date: the rest of it stays as it was.
  years = missing_fiscal_years(tx_date, recorded, _MAX_CHAINED_FISCAL_YEARS) if recorded else [scheduled_fiscal_year(tx_date, fiscal_year_start_month)]
  if not years:
    log.warning("Date too far past the last fiscal period to chain to", companyId=str(company_id), date=tx_date)
    return False

  previous_id = next((year["id"] for year in reversed(recorded) if year["period_end"] < years[0]["start"]), None)
  try:
    for year in years:
      previous_id = (await insert_fiscal_year_after(session, company_id, user_id, previous_id, year))["id"]
  except Exception as error:
    # A concurrent booking may have created the year, and the triggers refuse what the law does: the booking then answers
    # from what is there.
    log.error("Failed to create fiscal period:", error=error_message(error))  # noqa: TRY400 - logged as the TS log.error did
    return False
  return True


# ── The kontering a booking decision maps to ─────────────────────────────────────────────────────────────────────


class CategorizeContext(TypedDict):
  """The company a booking decision is read in, and what it decides before any mapping. vatRegistered as loaded: icke
  momsregistrerad verksamhet books no moms line (vat_registration.py)."""

  entityType: Any
  vatRegistered: bool | None
  fiscalYearStartMonth: int
  template: Mapping[str, Any] | None
  finalCategory: str


@dataclass(frozen=True, slots=True)
class StatedReverseChargeBox:
  """The box the caller stated for a reverse-charge booking: named at an agent or API door (`parameter`, the door's
  parameter for it), or chosen in the app for a whole selection (None). A cost account that reports another ruta 20-24
  itself is then refused, and so is a template that books another box. A box read off the underlag is no such statement,
  nor is the one a single row's review carries: the review names the account's box."""

  kind: Any
  parameter: str | None


async def resolve_categorize_context(session: AsyncSession, company_id: UUID | str, input_: Mapping[str, Any]) -> dict[str, Any]:
  """resolveCategorizeContext: the company settings a booking is read in and the template it names, `{ok: True, context}`; a
  refusal when the template is unknown or not for this legal form."""
  settings, _ = await _maybe_single(
    session, "SELECT entity_type, fiscal_year_start_month, vat_registered FROM company_settings WHERE company_id = :c", {"c": company_id}
  )
  entity_type = await resolve_company_entity_type(session, company_id, (settings or {}).get("entity_type"))
  template_id = input_.get("template_id")
  template = get_template_by_id(template_id) if template_id else None
  if template_id:
    if not template:
      return _refuse("TX_CATEGORIZE_INVALID_TEMPLATE", {"templateId": template_id, "reason": "unknown_template"})
    valid = validate_template_for_entity(template, entity_type)
    if not valid["valid"]:
      return _refuse("TX_CATEGORIZE_INVALID_TEMPLATE", {"templateId": template_id, "reason": valid["error"]})
  context: CategorizeContext = {
    "entityType": entity_type,
    "vatRegistered": (settings or {}).get("vat_registered"),
    "fiscalYearStartMonth": fiscal_year_start_month_for({**(settings or {}), "entity_type": entity_type}),
    "template": template,
    "finalCategory": _resolve_final_category(input_),
  }
  return {"ok": True, "context": context}


_CONFLICT_CODE = "TX_CATEGORIZE_REVERSE_CHARGE_ACCOUNT"


def _box_can_be_named(box: str) -> bool:
  """Whether a caller can state `box`: only rutor 20-22 have a kind in the doors' vocabulary."""
  return any(reverse_charge_kind_ruta(kind) == box for kind in REVERSE_CHARGE_TREATMENT_KINDS.values())


def _reverse_charge_account_refusal(account: str, conflict: Mapping[str, Any], stated: StatedReverseChargeBox | None) -> dict[str, Any]:
  """The refusal of a reverse-charge purchase on a cost account that cannot take it (reverse_charge_account_conflict), in
  the law's term (omvänd betalningsskyldighet, ML 2023:200 16 kap.). An account that declares a box outside 20-24 is told
  apart: there the reverse charge itself is wrong, not the account."""
  details: dict[str, Any] = {"reason": conflict["reason"], "account_number": account}
  if conflict["reason"] == "other_kind":
    own = conflict["box"].replace("ruta", "")
    asked_box = reverse_charge_kind_ruta(stated.kind) if stated else None
    asked = asked_box.replace("ruta", "") if asked_box else ""
    parameter = stated.parameter if stated else None
    # On an account that reports ruta 23 or 24 only no box, or the row on its own, gives the account's own.
    own_can_be_named = _box_can_be_named(conflict["box"])
    if parameter:
      named = {"sv": f"{parameter} anger ruta {asked}", "en": f"{parameter} names box {asked}"}
      right = {
        "sv": f"ange {f'ruta {own} eller ' if own_can_be_named else ''}ingen ruta, så gäller kontots egen",
        "en": f"name {f'box {own} or ' if own_can_be_named else ''}no box, and the account's own applies",
      }
    else:
      named = {"sv": f"den valda rutan är {asked}", "en": f"the box chosen is {asked}"}
      right = {
        "sv": f"{f'välj ruta {own}, eller ' if own_can_be_named else ''}bokför raden för sig i granskningen, som visar kontots ruta",
        "en": f"{f'choose box {own}, or ' if own_can_be_named else ''}book the row on its own in the review, which shows the account's box",
      }
    return _refuse(
      _CONFLICT_CODE,
      {**details, "account_box": conflict["box"], "requested_box": asked_box, "parameter": parameter or "reverse_charge_kind"},
      message={
        "sv": f"Konto {account} redovisar själv ruta {own}, men {named['sv']}: köpet skulle deklareras i en annan ruta än den angivna. "
        + f"Stämmer kontot, {right['sv']}. Annars bokför köpet på ett vanligt kostnadskonto, där underlagsparet bokför den angivna rutan.",
        "en": f"Account {account} reports box {own} itself, but {named['en']}: the purchase would be declared in another box than the one named. "
        + f"If the account is right, {right['en']}. Otherwise book the purchase on an ordinary cost account, where the basis pair books the box named.",
      },
    )
  if conflict["reason"] == "basis_offset":
    return _refuse(
      _CONFLICT_CODE,
      details,
      message={
        "sv": f"Konto {account} är motkontot till underlaget för omvänd betalningsskyldighet (ruta 20-24), inte ett kostnadskonto. "
        + "Bokför köpet på det kostnadskonto som köpet avser.",
        "en": f"Account {account} is the offset of the reverse-charge basis (boxes 20-24), not a cost account. "
        + "Book the purchase on the cost account it is for.",
      },
    )
  if conflict["reason"] == "no_rate":
    return _refuse(
      _CONFLICT_CODE,
      details,
      message={
        "sv": f"Momskoden för omvänd betalningsskyldighet på konto {account} har ingen momssats på 25, 12 eller 6 % i kontoplanen, "
        + "så underlaget skulle redovisas utan momssats och köpet deklareras två gånger. "
        + "Rätta kontots momssats i kontoplanen, eller bokför köpet på ett vanligt kostnadskonto.",
        "en": f"The reverse-charge momskod of account {account} has no rate of 25, 12 or 6 % in the chart of accounts, "
        + "so its basis would be reported without a rate and the purchase declared twice. "
        + "Correct the account's rate in the chart of accounts, or book the purchase on an ordinary cost account.",
      },
    )
  box = conflict["box"].replace("ruta", "")
  if conflict["box"] == "ruta37":
    message = {
      "sv": f"Konto {account} redovisar mellanmans inköp vid trepartshandel i ruta 37, utan utgående och ingående moms. "
      + "Ett sådant köp har ingen omvänd betalningsskyldighet: bokför det utan den, "
      + "annars deklareras köpet också i ruta 20-24 med moms i ruta 30-32 och 48.",
      "en": f"Account {account} reports a middleman's purchase in triangulation (trepartshandel) in box 37, without output or input VAT. "
      + "Such a purchase carries no reverse charge: book it without one, "
      + "or the purchase is also declared in boxes 20-24 with VAT in boxes 30-32 and 48.",
    }
  elif conflict["box"] == "ruta50":
    message = {
      "sv": f"Konto {account} är beskattningsunderlaget vid import (ruta 50), och momsen på en import är importmoms i ruta 60-62, "
      + "inte omvänd betalningsskyldighet. Bokför importen utan omvänd betalningsskyldighet, med importmomsen, "
      + "annars deklareras köpet också i ruta 20-24 med moms i ruta 30-32.",
      "en": f"Account {account} is the taxable amount on import (box 50), and the VAT on an import is import VAT in boxes 60-62, not reverse charge. "
      + "Book the import without reverse charge, with the import VAT, or the purchase is also declared in boxes 20-24 with VAT in boxes 30-32.",
    }
  else:
    message = {
      "sv": f"Konto {account} redovisar själv ruta {box}, så köpet skulle också deklareras i ruta 20-24. Bokför det utan omvänd betalningsskyldighet.",
      "en": f"Account {account} reports box {box} itself, so the purchase would also be declared in boxes 20-24. Book it without reverse charge.",
    }
  return _refuse(_CONFLICT_CODE, {**details, "account_box": conflict["box"]}, message=message)


def _template_box_refusal(by: Mapping[str, str], template_boxes: Sequence[str], stated: StatedReverseChargeBox) -> dict[str, Any] | None:
  """The refusal of a box named beside a template that does not book its purchase in exactly that box: one that books
  another box, or no reverse-charge purchase at all. None when it books the box named. A caller can name only rutor
  20-22, so a template's ruta 23 or 24 is offered as no box."""
  requested = reverse_charge_kind_ruta(stated.kind)
  if template_boxes and all(box == requested for box in template_boxes):
    return None
  parameter = stated.parameter or "reverse_charge_kind"
  asked = requested.replace("ruta", "")
  own = [box.replace("ruta", "") for box in template_boxes]
  details = {"field": parameter, **by, "template_boxes": list(template_boxes), "requested_box": requested}
  if not own:
    message = {
      "sv": f"Mallen bokför inget köp med omvänd betalningsskyldighet, men {parameter} anger ruta {asked}. Ange ingen ruta med mallen, "
      + "eller bokför ett sådant köp med en kategori och den angivna rutan.",
      "en": f"The template books no reverse-charge purchase, but {parameter} names box {asked}. Name no box with the template, "
      + "or book such a purchase by category with the box named.",
    }
    return _refuse("VALIDATION_ERROR", {**details, "message": message["en"]}, message=message)
  offer = len(own) == 1 and _box_can_be_named(template_boxes[0])
  message = {
    "sv": f"Mallen bokför köpet i {f'ruta {own[0]}' if len(own) == 1 else f'rutorna {" och ".join(own)}'}, men {parameter} anger ruta {asked}. "
    + f"Stämmer mallen, ange {f'ruta {own[0]} eller ' if offer else ''}ingen ruta. Annars bokför transaktionen med en kategori och den angivna rutan.",
    "en": f"The template books the purchase in {f'box {own[0]}' if len(own) == 1 else f'boxes {" and ".join(own)}'}, but {parameter} names box {asked}. "
    + f"If the template is right, name {f'box {own[0]} or ' if offer else ''}no box. Otherwise book the transaction by category with the box named.",
  }
  return _refuse("VALIDATION_ERROR", {**details, "message": message["en"]}, message=message)


async def build_categorize_mapping(
  session: AsyncSession,
  company_id: UUID | str,
  transaction: Mapping[str, Any],
  input_: Mapping[str, Any],
  context: CategorizeContext,
  *,
  log: Any,
  load_chart: ChartVatTreatmentsLoader | None = None,
  preview: bool = False,
  stated_reverse_charge_box: StatedReverseChargeBox | None = None,
) -> dict[str, Any]:
  """buildCategorizeMapping: the kontering a booking decision maps to on this row: the counterparty template, catalog
  template or category mapping, the underlag's moms, the row's own settlement account, the account override, the
  reverse-charge basis settled with the chart, the dimensions bag and the counter-leg guard. The booking posts these lines
  and the proposal preview shows them, so the two cannot differ. `{ok: True, mappingResult, settlementAccount,
  currencyCounterLegs}` or a refusal.

  `preview`, the proposal preview's: an account_override the chart lacks or has inactive is still placed, since the review
  activates the person's pick as it books; the booking itself re-checks it."""
  is_business = input_["is_business"]
  template = context["template"]
  counterparty_template_id = input_.get("counterparty_template_id") if is_business else None
  vat_treatment, vat_amount = input_.get("vat_treatment"), input_.get("vat_amount")
  amount = transaction["amount"]

  mapping_result: dict[str, Any]
  # Set when a template decides the lines: which one, and the kind of moms it books.
  booked_by_template: tuple[dict[str, str], str] | None = None
  if counterparty_template_id:
    # Learned codes the registry no longer accepts are dropped on load; an explicit dimensions bag is never filtered.
    match = await load_counterparty_template_match(session, company_id, counterparty_template_id)
    if not match:
      return _refuse("NOT_FOUND", {"resource": "counterparty_template", "id": counterparty_template_id})
    # Unknown moms has no line of its own in the replay: booked as the template it would go in without moms.
    if reviews_unknown_vat(match.template, context["vatRegistered"]):
      return _refuse("TX_CATEGORIZE_TEMPLATE_VAT_UNKNOWN", {"counterparty_template_id": counterparty_template_id})
    mapping_result = dict(build_mapping_result_from_counterparty_template(match, transaction, context["entityType"], context["vatRegistered"]))
    booked_by_template = ({"counterparty_template_id": counterparty_template_id}, moms_kind_of_template(match.template))
  elif template:
    # A template that names the skattekonto (1630) books the company's skattekonto account: 2012 for an enskild firma that
    # runs it there.
    skattekonto_account = await template_skattekonto_account_for(session, company_id, template)
    mapping_result = dict(build_mapping_result_from_template(template, transaction, context["entityType"], context["vatRegistered"], skattekonto_account))
    booked_by_template = ({"template_id": template["id"]}, moms_kind_of_treatment(template.get("vat_treatment")))
    if vat_amount is not None:
      # The underlag's moms replaces the template's rate-based line; the helper refuses a treatment it cannot apply to.
      try:
        mapping_result = apply_vat_amount_override(mapping_result, transaction, template.get("vat_treatment"), vat_amount)
      except Exception as err:
        return _refuse(
          "TX_CATEGORIZE_INVALID_VAT_AMOUNT", {"vat_amount": vat_amount, "vat_treatment": template.get("vat_treatment"), "reason": error_message(err)}
        )
  else:
    try:
      mapping_result = dict(
        build_mapping_result_from_category(
          context["finalCategory"],
          transaction,
          is_business,
          context["entityType"],
          vat_treatment,
          vat_amount,
          context["vatRegistered"],
          input_.get("reverse_charge_kind"),
        )
      )
    except Exception as err:
      if vat_amount is None:
        raise
      return _refuse("TX_CATEGORIZE_INVALID_VAT_AMOUNT", {"vat_amount": vat_amount, "vat_treatment": vat_treatment, "reason": error_message(err)})

  # A template books its own moms and never reads vat_treatment. A reverse charge stated beside one that books another kind
  # would post the template's moms instead: at a rate, the seller's VAT deducted as ingående moms, which
  # confirm_foreign_seller_vat states it is not (ML 2023:200 13 kap. 4 §, 2 kap. 12 §), and without moms, none of the
  # reverse charge. The kind the template books is compared, not its lines, for every direction.
  if booked_by_template and vat_treatment == "reverse_charge" and booked_by_template[1] != "reverse_charge":
    return _refuse(
      "VALIDATION_ERROR",
      {
        "field": "vat_treatment",
        **booked_by_template[0],
        "message": "The template books its own VAT, which is not reverse charge: book by category with "
        + 'vat_treatment "reverse_charge", or pick a reverse-charge template.',
      },
      message={
        "sv": "Mallen bokför sin egen moms, och den är inte omvänd skattskyldighet. Bokför transaktionen med en kategori och "
        + 'vat_treatment "reverse_charge" i stället, eller välj en mall för omvänd skattskyldighet.',
        "en": "The template books its own VAT, which is not reverse charge. Book the transaction by category with "
        + 'vat_treatment "reverse_charge" instead, or pick a reverse-charge template.',
      },
    )

  # Book the bank leg against the transaction's ACTUAL settlement account, whichever cash ledger the proposal named (the
  # 1930 placeholder, the ledger a counterparty template was learned on, crm#1046, or a company card's). The counter leg is
  # never rewritten.
  settlement_account = await resolve_settlement_account(session, company_id, transaction.get("cash_account_id"), log, transaction.get("currency"))
  card_ledgers = await load_card_ledgers(session, company_id) if needs_card_ledgers(mapping_result, amount, settlement_account) else []
  mapping_result = dict(apply_settlement_account(mapping_result, settlement_account, amount, card_ledgers))  # type: ignore[arg-type]

  # The override replaces the business side of a category booking, never a template's accounts. Re-validated at every
  # booking: the account can be deactivated between staging and approval.
  category_booking = not booked_by_template
  if input_.get("account_override") and category_booking:
    if not is_business:
      return _refuse(
        "VALIDATION_ERROR",
        {"field": "account_override", "message": "account_override cannot be combined with a private marking."},
        message={"sv": 'account_override kan inte kombineras med category "private".'},
      )
    try:
      mapping_result = await apply_account_override(
        session,
        company_id,  # type: ignore[arg-type]
        input_["account_override"],
        amount,
        mapping_result,
        # Explicit VAT intent: a stated treatment or an underlag vat_amount. Without it the override books gross.
        vat_treatment is not None or vat_amount is not None,
        allow_unlisted=preview,
      )
    except Exception as err:
      code = getattr(err, "code", None)
      if not isinstance(code, str) or isinstance(err, DBAPIError):
        raise
      return _refuse(code, {"accountNumber": input_["account_override"]}, message={"sv": error_message(err)})

  # A reverse-charge purchase, read on the set the builder booked and the account its cost line lands on, by the company's
  # momskoder. An account that cannot take it is refused: one that declares another box itself, where the basis pair would
  # declare the purchase a second time, and, for a box the caller stated, one whose own ruta 20-24 is another. Otherwise
  # the set keeps its 45xx/4598 basis pair only when the account does not report ruta 20-24 itself (crm#1096, #2919).
  rc_cost_accounts = reverse_charge_cost_accounts(mapping_result)
  # The boxes a template's purchase is declared in; none without a set.
  template_boxes: list[str] = []
  if rc_cost_accounts is not None:
    chart = await (load_chart or chart_vat_treatments_loader(session, company_id))()
    stated = stated_reverse_charge_box if category_booking else None
    for account in rc_cost_accounts:
      conflict = reverse_charge_account_conflict(account, chart.get(account), stated.kind if stated else None)  # type: ignore[arg-type]
      if conflict:
        return _reverse_charge_account_refusal(account, conflict, stated)
    if booked_by_template:
      template_boxes = reverse_charge_boxes_booked(mapping_result, chart) or []
    mapping_result = dict(reconcile_rc_basis_with_cost_lines(mapping_result, chart))
  # A template books its own box and never reads reverse_charge_kind. A box named beside it that it does not book is
  # refused, not dropped, so the preview's reverse_charge_kind is the box booked.
  if booked_by_template and stated_reverse_charge_box:
    refusal = _template_box_refusal(booked_by_template[0], template_boxes, stated_reverse_charge_box)
    if refusal:
      return refusal

  # An explicit bag tags the business lines (bank/VAT legs stay untagged); it wins over a learned bag.
  if input_.get("dimensions"):
    mapping_result["dimensions"] = input_["dimensions"]

  if not mapping_result.get("debit_account") or not mapping_result.get("credit_account"):
    return _refuse(
      "TX_CATEGORIZE_INVALID_MAPPING", {"debitAccount": mapping_result.get("debit_account"), "creditAccount": mapping_result.get("credit_account")}
    )

  # A payment to Skatteverket moves money to the skattekonto and carries no moms, so a category or account picked by mistake
  # ("Resor": 5890 with 25 %) cannot post input VAT on one (crm#1275). A manual multi-line booking states its lines itself.
  if is_skatteverket_payment(transaction) and mapping_result.get("vat_lines"):
    return _refuse("TX_CATEGORIZE_SKATTEVERKET_VAT", {"vatAccounts": [line["account_number"] for line in mapping_result["vat_lines"]]})

  # Issue #1643 problem 4: never book the COUNTER leg onto an orphaned cash-account ledger or a twin ledger of the
  # transaction's own bank account; a twin that is merely the stale BANK leg is rewritten to the settlement account.
  guarded = await guard_counter_legs(session, company_id, mapping_result, settlement_account, transaction.get("cash_account_id"))
  if guarded["refusedLedger"]:
    return _refuse(
      "TX_CATEGORIZE_ORPHANED_COUNTER_ACCOUNT",
      {"accountNumber": guarded["refusedLedger"]},
      message={
        "sv": f"Motkontot {guarded['refusedLedger']} är ett bankkonto som hör till transaktionens eget konto eller till en frånkopplad "
        + "bankanslutning och kan inte användas. Välj ett intäkts- eller kostnadskonto i stället."
      },
    )

  # The bank side of the pair is what the voucher books on the bank account, and the commit refuses it unless that is the
  # row's own ledger (guard_bank_booking_context). settle_bank_leg only moves a cash-ledger leg, so a mall or category built
  # for the other direction, or one that never touches the bank, is told here which account and which side.
  bank_side = guarded["mappingResult"]["credit_account"] if amount < 0 else guarded["mappingResult"]["debit_account"]
  if amount != 0 and bank_side != settlement_account:
    withdrawal = amount < 0
    if withdrawal:
      message = {
        "sv": f"Transaktionen är ett uttag från bankkontot, så konto {settlement_account} ska stå i kredit, men den valda konteringen sätter "
        + f"konto {bank_side} där. Välj en kategori eller mall som passar ett uttag, eller bokför raden manuellt.",
        "en": f"The transaction is a withdrawal from the bank account, so account {settlement_account} must be credited, but the chosen booking "
        + f"puts account {bank_side} there. Choose a category or template that fits a withdrawal, or book the row manually.",
      }
    else:
      message = {
        "sv": f"Transaktionen är en insättning till bankkontot, så konto {settlement_account} ska stå i debet, men den valda konteringen sätter "
        + f"konto {bank_side} där. Välj en kategori eller mall som passar en insättning, eller bokför raden manuellt.",
        "en": f"The transaction is a deposit into the bank account, so account {settlement_account} must be debited, but the chosen booking "
        + f"puts account {bank_side} there. Choose a category or template that fits a deposit, or book the row manually.",
      }
    return _refuse(
      "TRANSACTION_BOOK_BANK_LINE_DIRECTION",
      {"settlement_account": settlement_account, "required_side": "credit" if withdrawal else "debit", "booked_account": bank_side},
      message=message,
    )
  return {
    "ok": True,
    "mappingResult": guarded["mappingResult"],
    "settlementAccount": settlement_account,
    "currencyCounterLegs": guarded["currencyLegs"],
  }


# ── The service ──────────────────────────────────────────────────────────────────────────────────────────────────


async def _transaction_with_links(session: AsyncSession, company_id: UUID | str, tx_id: str) -> dict[str, Any] | None:
  """`select('*, transaction_voucher_links(journal_entry_id, role)').eq('id').eq('company_id').single()`; None on a
  refused read or no row."""
  try:
    async with session.begin_nested():
      row = (
        (await session.execute(text("SELECT * FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = :c"), {"id": tx_id, "c": company_id}))
        .mappings()
        .one_or_none()
      )
      if row is None:
        return None
      links = (
        (
          await session.execute(
            text("SELECT journal_entry_id, role FROM transaction_voucher_links WHERE transaction_id = :t ORDER BY created_at, id"), {"t": row["id"]}
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError:
    return None
  return {**pg_row(row), "transaction_voucher_links": [pg_row(link) for link in links]}


async def _link_transaction(
  session: AsyncSession, company_id: UUID | str, tx_id: str, values: Mapping[str, Any], expected_pointer: str | None
) -> tuple[list[dict[str, Any]], DBAPIError | None]:
  """The compare-and-set on the pointer as read (a stale one at a reversed verifikat, or NULL): a concurrent booking of the
  same row is not overwritten."""
  pointer = "journal_entry_id = CAST(:expected AS uuid)" if expected_pointer else "journal_entry_id IS NULL"
  evidence = values["link_evidence"]
  params = {**values, "link_evidence": None if evidence is None else json.dumps(evidence), "id": tx_id, "c": company_id}
  if expected_pointer:
    params["expected"] = expected_pointer
  try:
    async with session.begin_nested():
      rows = (
        (
          await session.execute(
            text(
              f"""UPDATE transactions
                     SET is_business = :is_business, category = :category, is_ignored = false, journal_entry_id = CAST(:journal_entry_id AS uuid),
                         link_basis = :link_basis, link_evidence = CAST(:link_evidence AS jsonb)
                   WHERE id = CAST(:id AS uuid) AND company_id = :c AND {pointer} RETURNING *"""
            ),
            params,
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError as error:
    return [], error
  return [pg_row(row) for row in rows], None


def one_click_refusal(snapshot: Mapping[str, Any], tx_id: str, proposal_id: str | None) -> dict[str, Any] | None:
  """oneClickRefusal: why a one click (review_shown False) may not book, `{proposal_id, reason}`, or None when it may: the
  proposal it names must be on offer for the row now, under the company's switch as read with it, and review_reason must
  let it through. No proposal named, none on offer or no switch read: the review opens, never skipped on a guess."""
  offered = (snapshot["byTransaction"].get(tx_id) or {}).get("proposals") or [] if proposal_id else []
  proposal = next((p for p in offered if p.get("template_id") == proposal_id), None)
  if not proposal or not snapshot.get("directBooking"):
    return {"proposal_id": proposal_id, "reason": "proposal_not_on_offer"}
  reason = review_reason(proposal, snapshot["directBooking"])
  return {"proposal_id": proposal_id, "reason": reason} if reason else None


def _supplier_of(reading: Any) -> SellerIdentity | None:
  supplier = reading.get("supplier") if isinstance(reading, Mapping) else None
  return supplier if isinstance(supplier, Mapping) else None


def _reading_value(reading: Any, block: str, key: str) -> Any:
  """`reading?.block?.key ?? null`."""
  part = reading.get(block) if isinstance(reading, Mapping) else None
  return part.get(key) if isinstance(part, Mapping) else None


def _seller_vat_verdict(
  underlag: dict[str, Any], documents: Sequence[Mapping[str, Any]], confirmed_foreign: bool, checks: list[dict[str, Any]]
) -> dict[str, Any] | None:
  """A reverse charge asked for on an underlag whose reading shows the seller's VAT, for every document the booking
  anchors: a refusal, or None with the check recorded and `underlag.foreign_seller_vat` set when the charge was stated
  foreign on at least one document."""
  confirmed = could_be_swedish_vat = False
  address_country: str | None = None
  for one in documents:
    reading = one["reading"]
    # The charge as the bulk door and the one click read it: the breakdown's groups, else the total's VAT.
    charged = seller_charged_vat(reading if isinstance(reading, Mapping) else None)
    verdict = seller_vat_on_reverse_charge(
      seller_vat=charged, total=_reading_value(reading, "totals", "total"), seller=_supplier_of(reading), confirmed_foreign=confirmed_foreign
    )
    if verdict["verdict"] == "refused":
      currency = _reading_value(reading, "invoice", "currency")
      not_confirmed = verdict["reason"] == "not_confirmed"
      asked_country = verdict["addressCountry"] if not_confirmed else None
      return _refuse(
        "TX_CATEGORIZE_REVERSE_CHARGE_SELLER_VAT",
        {
          "document_id": one["id"],
          "seller_vat_amount": charged,
          "currency": currency,
          "reason": verdict["reason"],
          **({"confirm_with": FOREIGN_SELLER_VAT_FLAG} if not_confirmed else {}),
          **({"address_country": asked_country} if asked_country else {}),
        },
        message=seller_vat_refusal_message(verdict["reason"], " ".join(p for p in (js_str(charged), currency) if p), asked_country),
      )
    if verdict["verdict"] == "confirmed":
      confirmed = True
      could_be_swedish_vat = could_be_swedish_vat or verdict["couldBeSwedishVat"]
      # A Swedish VAT number beside an address abroad: the approver reads what was stated.
      address_country = address_country or swedish_vat_number_abroad(_supplier_of(reading))
  if confirmed:
    underlag["foreign_seller_vat"] = {"could_be_swedish_vat": could_be_swedish_vat, **({"address_country": address_country} if address_country else {})}
    checks.append(warned("reverse_charge_seller_vat", FOREIGN_SELLER_VAT_FLAG))
  else:
    checks.append(passed("reverse_charge_seller_vat"))
  return None


def _period_refusal(verdict: Mapping[str, Any], transaction: Mapping[str, Any], is_business: bool) -> dict[str, Any]:
  """A locked period. A private marking's code names the ignore path (issue #1661): the row is usually no affärshändelse at
  all."""
  return _refuse(
    "PERIOD_LOCKED" if is_business else "TX_CATEGORIZE_PRIVATE_PERIOD_LOCKED",
    {
      "transaction_date": transaction["date"],
      "reason": verdict.get("reason"),
      "fiscal_period_id": verdict.get("fiscal_period_id"),
      **({} if is_business else {"suggested_action": "ignore"}),
    },
    transaction=transaction,
  )


async def categorize_transaction(
  session: AsyncSession,
  user_id: UUID | str,
  company_id: UUID | str,
  tx_id: str,
  input_: Mapping[str, Any],
  *,
  on_booked: str,
  dry_run: bool = False,
  exclude: Mapping[str, Sequence[str]] | None = None,
  load_chart: ChartVatTreatmentsLoader | None = None,
  suggestion_snapshot: Mapping[str, Any] | None = None,
  force_via: str | None = None,
  invoice_match_intercept: bool = True,
  reverse_charge_box_param: str | None = None,
  reverse_charge_box_chosen: bool = False,
  without_review: bool = False,
  log: Any = log,
) -> dict[str, Any]:
  """categorizeTransaction: categorize one bank transaction: resolve the kontering, run every guard, and (unless a dry run)
  post the verifikat, mark the row booked and carry its underlag onto the verifikat. `input_` is a CategorizeInput.

  Refusals are coded results; only an unexpected failure raises. Nothing is written before the verifikat is posted except
  the force/allow_duplicate dismissal record and a missing räkenskapsår, both on a live call only.

  - on_booked: a row whose pointer names a posted verifikat. 'update_flags' (the dashboard and v1 doors) updates its flags
    and leaves the verifikat alone; 'refuse' (the approval doors): an approved booking that books nothing is no success.
  - exclude: same-batch siblings for the duplicate guard; load_chart, suggestion_snapshot: shared by a batch.
  - force_via: stored on an honoured force (v1 passes 'api_force').
  - invoice_match_intercept: off at the approval doors, where an agent has no confirm field.
  - reverse_charge_box_param: agent and API doors (#94): a reverse charge sent without reverse_charge_kind reads its box off
    the underlag's seller and the category, and is refused when that cannot tell it and the booking would carry a basis
    pair. The value is the door's parameter for the box, named in the refusal.
  - reverse_charge_box_chosen: the dashboard's Bokför valda: the box was chosen for a whole selection, so it is compared
    with an account's own as a named one is; no box is read off the underlag.
  - without_review: the person books without seeing this booking's review: a booking a booking review rule matches is then
    refused, as for a one click, and the commit is never stamped as reviewed (accounted#130 step 2)."""
  tx_log = log.bind(transactionId=tx_id)
  is_business = input_["is_business"]

  # The junction rows ride along on the same read: a row bulk-booked into a samlingsverifikat or split over several
  # verifikat (1:N, #1553) carries journal_entry_id = NULL, and the pointer alone would let it be booked a second time.
  transaction = await _transaction_with_links(session, company_id, tx_id)
  if transaction is None:
    return _refuse("TX_CATEGORIZE_TX_NOT_FOUND")
  junction_links = transaction.pop("transaction_voucher_links")
  amount = transaction["amount"]

  def refuse_for(code: str, details: Mapping[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    return _refuse(code, details, transaction=transaction, **extra)

  # A stale pointer at a reversed verifikat does not count as booked: the row reads as "utan koppling" and must be bookable
  # again (issue #988); the update below uses the observed pointer as its compare-and-set value.
  bookable = await assert_transaction_bookable(
    session, company_id, {"id": tx_id, "journal_entry_id": transaction.get("journal_entry_id"), "transaction_voucher_links": junction_links}
  )
  # The guards this booking runs, in order, for its decision record.
  checks: list[dict[str, Any]] = []
  would_book = True
  if not bookable["ok"]:
    if on_booked != "update_flags" or bookable["via"] != "pointer":
      return refuse_for(bookable["code"], {"journal_entry_id": bookable["journalEntryId"], "via": bookable["via"]})
    if not dry_run:
      return await _update_flags_only(session, company_id, transaction, input_)
    # A dry run on a booked row previews the kontering a fresh row would get.
    would_book = False
  else:
    checks.append(passed("already_booked"))

  # A one click is booked only when the policy lets that proposal through without a review, judged on what is on offer now,
  # before any guard writes anything. The snapshot is the one the decision is recorded with.
  if would_book and not dry_run and input_.get("review_shown") is False:
    if suggestion_snapshot is None:
      suggestion_snapshot = await snapshot_suggestions(session, company_id, [tx_id])
    one_click = one_click_refusal(suggestion_snapshot, tx_id, input_.get("proposal_id"))
    if one_click:
      return refuse_for("TX_CATEGORIZE_REVIEW_REQUIRED", one_click)

  # Booking-time duplicate guard: refuse a second verifikat for an affärshändelse the ledger already books. `force` bound to
  # the reviewed candidate books anyway; the agent doors' allow_duplicate does too without naming it. Either bypass leaves a
  # behandlingshistorik record on a live call (BFNAR 2013:2 p. 9.16). The skattekonto half needs the kontering and runs
  # after the mapping below; a force naming its candidate is bound there (deferred_force).
  target = booking_duplicate.booking_target(transaction)
  deferred_force: str | None = None
  forced_over_bank_candidate = False
  if would_book:
    if input_.get("allow_duplicate") is True:
      if not dry_run:
        checks.append(duplicate_check(await _record_allowed_duplicate(session, company_id, user_id, target, exclude, tx_log)))
    else:
      guard = await run_booking_duplicate_guard(
        session,
        company_id,
        user_id,
        target,
        input_,
        tx_log,
        exclude=exclude,
        record_dismissal=not dry_run,
        via=force_via,
        defer_force_to_skattekonto=True,
      )
      if not guard["ok"]:
        return refuse_for(guard["code"], guard["details"])
      deferred_force = guard.get("deferredForce")
      if not deferred_force:
        checks.append(duplicate_check(guard["verdict"]))
      forced_over_bank_candidate = guard["verdict"]["kind"] == "forced"

  resolved = await resolve_categorize_context(session, company_id, input_)
  if not resolved["ok"]:
    return {**resolved, "transaction": transaction}
  context: CategorizeContext = resolved["context"]
  final_category = context["finalCategory"]
  reverse_charge = input_.get("vat_treatment") == "reverse_charge"

  # The underlag's own reading: shown on a preview, and the check on a reverse charge asked for on an invoice where the
  # seller charged moms. Refused by default, since Swedish moms on an invoice is ordinary ingående moms. Booked when the
  # caller states the charge is foreign VAT debited in error (crm#1765): the buyer is still liable (ML 16 kap. 9 §) on all
  # the seller was paid, which is the bank row's amount the mapping takes as cost and basis, and no line deducts the
  # seller's VAT. A document naming a Swedish seller is refused whatever is stated.
  underlag: dict[str, Any] | None = None
  document_seller: SellerIdentity | None = None
  documents, read_error = await _categorize_underlag_documents(session, company_id, transaction, input_, dry_run)
  # An underlag that could not be read is not one without the seller's VAT: a reverse charge waits for it.
  if read_error and reverse_charge:
    return refuse_for("INTERNAL_ERROR", cause=read_error)
  if documents:
    reading = documents[0]["reading"]
    document_seller = _supplier_of(reading)
    total, currency = _reading_value(reading, "totals", "total"), _reading_value(reading, "invoice", "currency")
    row_currency = transaction.get("currency") or "SEK"
    underlag = {
      "document_id": documents[0]["id"],
      "total": total,
      "vat_amount": _reading_value(reading, "totals", "vatAmount"),
      "currency": currency,
      "matches_row_amount": amount_agrees_for_match(total, currency or "SEK", None, amount, row_currency, amount),
    }
  if underlag is not None and reverse_charge:
    seller_vat_refusal = _seller_vat_verdict(underlag, documents, input_.get("confirm_foreign_seller_vat") is True, checks)
    if seller_vat_refusal:
      return {**seller_vat_refusal, "transaction": transaction}

  # The box the caller stated: checked against a cost account that reports its own. One read off the underlag below is not
  # checked, the account's own box decides.
  stated_box = (
    StatedReverseChargeBox(input_["reverse_charge_kind"], reverse_charge_box_param)
    if input_.get("reverse_charge_kind") and (reverse_charge_box_param or reverse_charge_box_chosen)
    else None
  )
  # A reverse charge without its box, at an agent or API door (#94): the box its underlag's seller and the category give,
  # never ruta 21 by default. Read only for a category booking: a template states its own lines.
  box_unknown: Any = None
  if (
    reverse_charge_box_param
    and reverse_charge
    and not input_.get("reverse_charge_kind")
    and is_business
    and not context["template"]
    and not input_.get("counterparty_template_id")
    and final_category.startswith("expense_")
  ):
    # A Swedish VAT number beside an address abroad, confirmed as a seller not established here: the address's country, for a
    # service.
    document_region = purchase_seller_region(document_seller) or (
      confirmed_abroad_region(document_seller, final_category) if input_.get("confirm_foreign_seller_vat") is True else None
    )
    # The inbox item is read only where it can change the box: for the region when the row's document names none, and for
    # goods, which a Swedish VAT number abroad on any underlag leaves unboxed.
    item: _ItemSeller | None = None
    if input_.get("inbox_item_id") and (not document_region or is_reverse_charge_goods(final_category)):
      try:
        item = await _inbox_item_seller_by_id(session, company_id, input_["inbox_item_id"])
      except _UnderlagUnreadError:
        # An item that could not be read is not one that names nobody: a failure of ours to retry, not a box for the caller
        # to name.
        tx_log.error("inbox item unreadable for the reverse-charge box", inboxItemId=input_["inbox_item_id"])
        return refuse_for("INTERNAL_ERROR")
    # Goods are left unboxed when any underlag the booking anchors shows a Swedish VAT number abroad.
    sellers = [*(_supplier_of(one["reading"]) for one in documents), item.seller if item else None]
    box = reverse_charge_box_for(document_region or (item.region if item else None), final_category, sellers)
    if box["ok"]:
      input_ = {**input_, "reverse_charge_kind": box["kind"]}
    else:
      box_unknown = box["reason"]

  mapped = await build_categorize_mapping(
    session, company_id, transaction, input_, context, log=tx_log, load_chart=load_chart, stated_reverse_charge_box=stated_box
  )
  if not mapped["ok"]:
    return {**mapped, "transaction": transaction}
  mapping_result, settlement_account = mapped["mappingResult"], mapped["settlementAccount"]

  # A feed row (Stripe) on a day a samlingsverifikat or the migrated ledger already holds is the same money a second time
  # (accounted#101): link it to that verifikat or ignore it. Bank rows are never read for.
  if would_book:
    covered = await covered_feed_rows(session, company_id, [transaction], lambda _id: settlement_account)
    if covered:
      coverage = {key: value for key, value in covered[0].items() if key != "transaction_ids"}
      return refuse_for("TX_CATEGORIZE_LEDGER_DAY_COVERED", coverage, message=covered_day_message(covered, 1))

  # The default would decide the box only where a basis pair is booked: a cost account whose momskod reports ruta 20-24, or
  # an override onto a basis account, decides it itself (crm#1096).
  if box_unknown and any(line["debit_amount"] > 0 and is_reverse_charge_basis_account(line["account_number"]) for line in mapping_result["vat_lines"]):
    return refuse_for(
      "TX_CATEGORIZE_REVERSE_CHARGE_BOX_UNKNOWN",
      {"reason": box_unknown, "parameter": reverse_charge_box_param},
      message=reverse_charge_box_ask(box_unknown, reverse_charge_box_param),  # type: ignore[arg-type]
    )
  # The mapping returns only after guard_counter_legs let its legs through.
  checks.append(passed("counter_legs"))

  # Every account the verifikat posts to must be in the chart or seedable from BAS: a missing one would otherwise make the
  # engine raise mid-flight.
  missing_accounts = await find_unresolvable_accounts(session, company_id, collect_mapping_result_accounts(mapping_result))  # type: ignore[arg-type]
  if missing_accounts:
    tx_log.warning("mapping references inactive/unknown accounts", missingAccounts=missing_accounts)
    return refuse_for(
      "ACCOUNTS_NOT_IN_CHART",
      {"account_numbers": missing_accounts},
      message={"sv": f"Följande konton behöver aktiveras: {', '.join(missing_accounts)}"},
    )
  checks.append(passed("chart"))

  # Hard blocks (accounted#130 step 2): a booking a booking review rule matches is booked only by a person from its review.
  # Refused here before anything more is written; the commit holds the same line for whatever gets past. A dry run previews
  # it: staging is how an agent hands such a booking to a person. Without an actor scope the database decides alone.
  review_skipped = input_.get("review_shown") is False or without_review
  booking_actor = get_actor()
  if would_book and not dry_run and (review_skipped or (booking_actor is not None and not is_person_review(booking_actor))):
    try:
      review_lines = build_transaction_entry_lines(transaction, mapping_result)
    except Exception:
      # The engine refuses the same booking below, with its own code.
      review_lines = None
    matched = await match_booking_of_rows(session, company_id, [transaction], review_lines) if review_lines is not None else []
    if matched:
      if booking_actor is not None and booking_actor.type == "user":
        return refuse_for("TX_CATEGORIZE_REVIEW_REQUIRED", {"proposal_id": input_.get("proposal_id"), "reason": "booking_blocked", "matched_rules": matched})
      return refuse_for("BOOKING_REVIEW_REQUIRED", {"transaction_id": tx_id, "matched_rules": matched})

  # The booking guard's skattekonto half (issue #50): a tax account booked straight from the bank when the skattekonto booked
  # the same tax this month. It judges the kontering, so it runs here; a force already bound to a bank-line candidate covers
  # the booking.
  if would_book and not forced_over_bank_candidate:
    tax = await run_skattekonto_tax_guard(
      session,
      company_id,
      user_id,
      {**target, "counter_lines": _kontering_lines(transaction, mapping_result)},
      input_,
      tx_log,
      exclude=exclude,
      record_dismissal=not dry_run,
      via=force_via,
      deferred_force=deferred_force,
    )
    if not tax["ok"]:
      return refuse_for(tax["code"], tax["details"])
    if tax["verdict"]:
      # One duplicate check per booking: this verdict replaces the bank-line halves' allow_duplicate record, or is the
      # deferred force's.
      at = next((i for i, check in enumerate(checks) if check["id"] == "duplicate"), None)
      if at is None:
        checks.append(duplicate_check(tax["verdict"]))
      else:
        checks[at] = duplicate_check(tax["verdict"])

  # Invoice-match intercept: a plain 244x / 151x categorization an open supplier / customer invoice covers is refused with
  # the candidates, so the payment is matched instead of booked twice; confirm_no_match keeps it.
  if would_book and invoice_match_intercept:
    debit_account, credit_account = mapping_result["debit_account"], mapping_result["credit_account"]
    suggestion = await OPEN_INVOICES.find_categorize_interception(
      session,
      company_id,
      {
        "transaction": transaction,
        "debitAccount": debit_account,
        "creditAccount": credit_account,
        "isBusiness": is_business,
        "confirmNoMatch": input_.get("confirm_no_match"),
      },
      tx_log,
    )
    if suggestion:
      return refuse_for(suggestion["code"], suggestion["details"])
    # Recorded only where the intercept applies: a 5410 booking has no invoice to match.
    side = invoice_match_side(amount, debit_account, credit_account, is_business)
    if side:
      checks.append(warned("invoice_match", "confirm_no_match") if input_.get("confirm_no_match") else passed("invoice_match", side))

  if would_book:
    # Issue #1661: a private marking books eget uttag/insättning, so a locked period refuses it like any verifikat.
    period_lock = await public_v1.check_period_lock(session, company_id, transaction["date"])
    if period_lock.get("locked"):
      return _period_refusal(period_lock, transaction, is_business)
    # After the lock: a refused booking leaves no year behind, and a date without a year is still judged by the company's
    # lock date.
    if not dry_run:
      await ensure_fiscal_period(session, user_id, company_id, transaction["date"], context["fiscalYearStartMonth"])
    checks.append(passed("period_lock"))

  if dry_run:
    try:
      lines = build_transaction_entry_lines(transaction, mapping_result)
    except TransactionMissingSekValueError as err:
      return _missing_sek_refusal(err, transaction)
    except TransactionLinesNotBalancedError as err:
      return lines_not_balanced_refusal(err, transaction, input_)
    # An API key's unattended ceiling, which the booking's commit asks: the preview answers what the booking would.
    over_ceiling = unattended_ceiling_refusal(debit_total(lines)) if would_book else None
    if over_ceiling:
      return refuse_for(over_ceiling.code, {"attempted": over_ceiling.attempted, "limit": over_ceiling.limit}, cause=over_ceiling)
    return {
      "ok": True,
      "dryRun": True,
      "preview": {
        "category": final_category,
        "mappingResult": mapping_result,
        "lines": lines,
        "would_create_journal_entry": would_book,
        "already_had_journal_entry": not would_book,
        "underlag": underlag,
        "transaction": transaction,
        **({"reverse_charge_kind": input_["reverse_charge_kind"]} if input_.get("reverse_charge_kind") else {}),
        **({"currency_counter_legs": mapped["currencyCounterLegs"]} if mapped["currencyCounterLegs"] else {}),
      },
    }

  # What was on offer, taken before the booking and its learning.
  if suggestion_snapshot is None:
    suggestion_snapshot = await snapshot_suggestions(session, company_id, [tx_id])
  template = context["template"]
  # The voucher carries the rules its decision was made under, and the business event of the posting port.
  options: Any = {
    "rubricVersion": suggestion_snapshot.get("ruleVersion"),
    "businessEvent": {
      "category": final_category,
      "source": "counterpartyTemplate" if input_.get("counterparty_template_id") and is_business else "bookingTemplate" if template else "category",
      "vatTreatment": input_.get("vat_treatment") or (template.get("vat_treatment") if template else None),
      # The basis the row is stamped with below, resolved in the same scope.
      "linkBasis": link_basis_columns("user_created"),
      "inboxItemId": input_.get("inbox_item_id"),
      "proposalId": input_.get("proposal_id"),
      "templateId": template["id"] if template else None,
      "counterpartyTemplateId": input_.get("counterparty_template_id") if is_business else None,
    },
  }

  async def create_entry() -> dict[str, Any] | None:
    return await create_transaction_journal_entry(session, company_id, user_id, transaction, mapping_result, input_.get("notes"), options)

  try:
    # A booking the person did not review is never stamped as reviewed.
    if review_skipped and booking_actor is not None:
      booked_entry = await run_with_actor(replace(booking_actor, without_review=True), create_entry)
    else:
      booked_entry = await create_entry()
  except AccountsNotInChartError as err:
    # An account deactivated between the check above and the engine call.
    return refuse_for(
      "ACCOUNTS_NOT_IN_CHART",
      {"account_numbers": err.accountNumbers},
      message={"sv": f"Följande konton behöver aktiveras: {', '.join(err.accountNumbers)}"},
      cause=err,
    )
  except TransactionMissingSekValueError as err:
    return _missing_sek_refusal(err, transaction)
  except TransactionLinesNotBalancedError as err:
    # The built lines do not balance: refused before any draft, nothing posted.
    return lines_not_balanced_refusal(err, transaction, input_)
  except UnattendedCommitLimitExceededError as err:
    # Above the API key's unattended ceiling: nothing was posted and the row stays in "Att bokföra" for a person.
    return refuse_for(err.code, {"attempted": err.attempted, "limit": err.limit}, cause=err)
  except BookingReviewRequiredError as err:
    # A booking review rule matched in the database (accounted#130): nothing was posted. A person's one click opens the
    # review; anyone else stages.
    if booking_actor is not None and booking_actor.type == "user":
      return refuse_for("TX_CATEGORIZE_REVIEW_REQUIRED", {"proposal_id": input_.get("proposal_id"), "reason": "booking_blocked"}, cause=err)
    return refuse_for(err.code, {"transaction_id": tx_id}, cause=err)
  except BookingReviewLimitError as err:
    return refuse_for(err.code, {"amount_sek": err.amountSek, "limit_sek": err.limitSek}, cause=err)
  except Exception as err:
    # Fail closed (issue #1947): the verifikat IS the booking, so nothing is written and the row stays in "Att bokföra". A
    # named database refusal is a 409 the person can act on: warn. Anything else is a failure of ours.
    cause_code = get_structured_error(err).code
    entry = get_error_entry(cause_code)
    if entry and entry.http_status == 409:
      tx_log.warning("journal entry creation failed", error=repr(err))
    else:
      tx_log.error("journal entry creation failed", error=repr(err))
    sv = get_error_message(err, context="transaction")
    return refuse_for(
      "TX_CATEGORIZE_JOURNAL_ENTRY_FAILED",
      {"cause": cause_code, "message": sv},
      message={"sv": sv, "en": get_error_message(err, context="transaction", locale="en")},
      cause=err,
    )

  # None WITHOUT an error: no OPEN period covers the date and the pre-FY clamp does not apply, no räkenskapsår there at all
  # or a closed one. check_period_lock tells the two apart for an honest code.
  if not booked_entry:
    verdict = await public_v1.check_period_lock(session, company_id, transaction["date"])
    if verdict.get("locked"):
      return _period_refusal(verdict, transaction, is_business)
    return refuse_for("NO_OPEN_PERIOD_FOR_DATE", {"transaction_date": transaction["date"], "reason": "no_fiscal_period"})
  journal_entry_id = str(booked_entry["id"])

  await record_decisions(
    session,
    suggestion_snapshot,
    [
      {
        "transactionId": tx_id,
        "actedOn": input_.get("proposal_id"),
        # Only the dashboard says; every other door leaves review_shown null.
        **({"reviewShown": input_["review_shown"]} if input_.get("review_shown") is not None else {}),
        "final": final_from_categorize(
          journal_entry=booked_entry,
          mapping_result=mapping_result,
          amount=amount,
          template_id=input_.get("template_id"),
          counterparty_template_id=input_.get("counterparty_template_id"),
          category=(input_.get("category") or final_category) if is_business else "private",
          vat_treatment=input_.get("vat_treatment"),
        ),
        "checks": checks,
      }
    ],
    user_id,
  )

  # The verifikat was booked from this bank line; the request scope says who (link_basis). The link's guard refuses with
  # CASH_ACCOUNT_OPERATION_BUSY while another booking of the company is being numbered: nothing was written then and the
  # verifikat is already posted, so the link is tried again before the verifikat is given up, which costs a storno.
  values = {"is_business": is_business, "category": final_category, "journal_entry_id": journal_entry_id, **link_basis_columns("user_created")}
  updated, update_error = await retry_while_cash_account_busy(
    lambda: _link_transaction(session, company_id, tx_id, values, transaction.get("journal_entry_id")), lambda outcome: is_cash_account_busy(outcome[1])
  )
  if update_error is not None or not updated:
    await reverse_orphaned_journal_entry(session, company_id, user_id, journal_entry_id, _ORPHAN_REVERSAL_NOTE)
    if update_error is None:
      return refuse_for("TX_CATEGORIZE_RACE")
    # Still busy after the retries: the retryable 409 the person can act on, not a failure of ours.
    if is_cash_account_busy(update_error):
      tx_log.warning("failed to update transaction: bank accounts busy", error=pg_error_message(update_error))
      return refuse_for("CASH_ACCOUNT_OPERATION_BUSY", cause=update_error)
    tx_log.error("failed to update transaction", error=pg_error_message(update_error))
    return refuse_for(_update_failure_code(update_error), cause=update_error)
  updated_transaction = updated[0]

  # The inbox item the booking started from joins the row's matched items, so the propagation below anchors its underlag and
  # stamps it booked. An item another verifikat or a supplier invoice already consumed is left alone.
  if input_.get("inbox_item_id"):
    try:
      async with session.begin_nested():
        await session.execute(
          text("""
            UPDATE invoice_inbox_items SET matched_transaction_id = CAST(:t AS uuid)
             WHERE id = CAST(:id AS uuid) AND company_id = :c AND created_journal_entry_id IS NULL AND created_supplier_invoice_id IS NULL
          """),
          {"t": tx_id, "id": input_["inbox_item_id"], "c": company_id},
        )
    except DBAPIError as error:
      tx_log.warning("failed to match the inbox item to the booked row (non-critical)", error=pg_error_message(error))

  # Anchor the row's pinned document and the matched inbox items' underlag on the new verifikat (BFL 7 kap). Best-effort by
  # contract: the verifikat is posted, and re-running the step repairs a failed link.
  await propagate_underlag_for_booked_transaction(session, company_id, tx_id, journal_entry_id)

  # A counter line on another bank-fed account (a transfer to the savings account, a card bill) meets that account's open
  # row, so the transfer's other row is not left to be booked a second time. Best-effort.
  await link_other_account_rows(
    session,
    company_id,
    user_id,
    {"journal_entry_id": journal_entry_id, "entry_date": booked_entry["entry_date"], "lines": booked_entry.get("lines") or []},
    [settlement_account],
    tx_log,
  )

  # Learning runs only after the booking won its write. direction_mismatch = a mirrored refund/repayment booking; learning it
  # would store backwards accounts.
  if is_business and transaction.get("merchant_name") and not mapping_result.get("direction_mismatch"):
    try:
      # A card row teaches the 1930 placeholder, never its card ledger, so the rule replays on a bank row too.
      learned = learnable_bank_pair(mapping_result, amount)
      await save_user_mapping_rule(
        session,
        company_id,
        transaction["merchant_name"],
        learned["debit_account"],
        learned["credit_account"],
        not is_business,
        input_.get("user_description"),
        input_.get("template_id"),
      )
    except Exception as err:
      tx_log.warning("failed to save mapping rule (non-critical)", error=repr(err))
  try:
    # Booked on a counterpart template: a text it does not carry yet becomes its alias instead of a second template
    # (accounted#36).
    await upsert_counterparty_template(
      session,
      company_id,
      transaction,
      mapping_result,  # type: ignore[arg-type]
      "user_approved",
      booked_on_template_id=input_.get("counterparty_template_id") if is_business else None,
      vat_registered=context["vatRegistered"],
    )
  except Exception as err:
    tx_log.warning("failed to upsert counterparty template (non-critical)", error=repr(err))

  vat_lines = mapping_result.get("vat_lines") or []
  try:
    await event_bus.emit(
      event(
        TransactionCategorized(
          transaction=updated_transaction,
          account=mapping_result["debit_account"],
          tax_code=(vat_lines[0].get("account_number") if vat_lines else None) or "",
          user_id=str(user_id),
          company_id=str(company_id),
        )
      ),
      session=session,
    )
  except Exception as err:
    tx_log.warning("transaction.categorized emit failed (non-critical)", error=repr(err))

  return {
    "ok": True,
    "dryRun": False,
    "booked": {
      "journal_entry_created": True,
      "journal_entry_id": journal_entry_id,
      "category": final_category,
      "already_had_journal_entry": False,
      "transaction": updated_transaction,
      "checks": checks,
    },
  }


def _update_failure_code(error: DBAPIError) -> str:
  return "TX_CATEGORIZE_IGNORED_CONFLICT" if get_structured_error(error).code == "TX_CATEGORIZE_IGNORED_CONFLICT" else "INTERNAL_ERROR"


async def _update_flags_only(session: AsyncSession, company_id: UUID | str, transaction: Mapping[str, Any], input_: Mapping[str, Any]) -> dict[str, Any]:
  """updateFlagsOnly: the documented fast path for a row a posted verifikat already books: set its flags, leave the
  verifikat alone (immutable once posted, BFL 5 kap)."""
  category = _resolve_final_category(input_)
  try:
    async with session.begin_nested():
      await session.execute(
        text("UPDATE transactions SET is_business = :b, category = :cat, is_ignored = false WHERE id = CAST(:id AS uuid) AND company_id = :c"),
        {"b": input_["is_business"], "cat": category, "id": transaction["id"], "c": company_id},
      )
  except DBAPIError as error:
    return _refuse(_update_failure_code(error), cause=error, transaction=transaction)
  return {
    "ok": True,
    "dryRun": False,
    "booked": {
      "journal_entry_created": False,
      "journal_entry_id": transaction.get("journal_entry_id"),
      "category": category,
      "already_had_journal_entry": True,
      "transaction": transaction,
      # Nothing was booked, so no booking guard ran.
      "checks": [],
    },
  }


def _missing_sek_refusal(err: TransactionMissingSekValueError, transaction: Mapping[str, Any]) -> dict[str, Any]:
  log.warning("categorize refused: foreign transaction has no SEK value", txId=transaction["id"], currency=err.currency)
  return _refuse(err.code, {"currency": err.currency, "transaction_date": err.date}, cause=err, transaction=transaction)


def lines_not_balanced_refusal(err: TransactionLinesNotBalancedError, transaction: Mapping[str, Any], input_: Mapping[str, Any]) -> dict[str, Any]:
  """linesNotBalancedRefusal: the refusal for a kontering whose lines do not balance on this row: a 400 that names the two
  totals and what to do instead. The proposal preview answers with it too."""
  counterparty_template_id = input_.get("counterparty_template_id")
  # Warn, with what it takes to find the kontering: a learned pattern that cannot be replayed is ours to look at.
  log.warning(
    "categorize refused: built lines do not balance",
    txId=transaction["id"],
    totalDebit=err.totalDebit,
    totalCredit=err.totalCredit,
    fromLinePattern=err.fromLinePattern,
    counterpartyTemplateId=counterparty_template_id,
    templateId=input_.get("template_id"),
    category=input_.get("category"),
    currency=transaction.get("currency"),
  )
  debit, credit = _format_prose_amount(err.totalDebit), _format_prose_amount(err.totalCredit)
  if err.fromLinePattern:
    message = {
      "sv": f"Den inlärda konteringen för motparten passar inte den här transaktionen: raderna ger {debit} kr i debet och {credit} kr i kredit "
      + "och går inte ihop. Inget är bokfört. Välj en kategori eller ett konto i stället, eller bokför raden manuellt.",
      "en": f"The learned booking for this counterparty does not fit this transaction: its lines give {debit} kr in debit and {credit} kr in credit "
      + "and do not balance. Nothing was booked. Pick a category or an account instead, or book the row manually.",
    }
  else:
    message = {
      "sv": f"Konteringen går inte ihop för den här transaktionen: raderna ger {debit} kr i debet och {credit} kr i kredit. "
      + "Inget är bokfört. Välj en annan kategori eller mall, eller bokför raden manuellt.",
      "en": f"The booking does not balance for this transaction: its lines give {debit} kr in debit and {credit} kr in credit. "
      + "Nothing was booked. Pick another category or template, or book the row manually.",
    }
  return _refuse(
    err.code,
    {
      "total_debit": to_double(err.totalDebit),
      "total_credit": to_double(err.totalCredit),
      "from_line_pattern": err.fromLinePattern,
      **({"counterparty_template_id": counterparty_template_id} if counterparty_template_id else {}),
    },
    message=message,
    cause=err,
    transaction=transaction,
  )


def _kontering_lines(transaction: Mapping[str, Any], mapping_result: Mapping[str, Any]) -> list[dict[str, Any]] | None:
  """The lines the booking would post, ledger sign, for the guard's skattekonto half. None when they cannot be built (a
  foreign row with no SEK value: the booking itself refuses that later), which leaves the half out."""
  try:
    return [
      {"account_number": line["account_number"], "net": to_double(line["debit_amount"] or 0) - to_double(line["credit_amount"] or 0)}
      for line in build_transaction_entry_lines(transaction, mapping_result)
    ]
  except Exception:
    return None


async def _record_allowed_duplicate(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, target: Mapping[str, Any], exclude: Mapping[str, Any] | None, tx_log: Any
) -> dict[str, Any]:
  """allow_duplicate bypassed the guard without naming the candidate. Booking over a possible double-booking still has to
  leave a durable behandlingshistorik record (BFNAR 2013:2 p. 9.16): re-detect to capture the dismissed candidate.
  Best-effort: a logging failure never blocks a booking. Answers the duplicate verdict."""
  try:
    dismissed = await booking_duplicate.detect_booking_duplicate(session, company_id, target, exclude)
  except Exception as err:
    tx_log.warning("duplicate detection for the allow_duplicate record failed", error=repr(err))
    return {"kind": "detection_failed"}
  if not dismissed:
    return {"kind": "allowed_none"}
  try:
    await booking_duplicate.record_duplicate_dismissal(
      session, company_id, user_id, target["id"], booking_duplicate.dismissal_payload(target["id"], dismissed, "allow_duplicate")
    )
  except Exception as err:
    tx_log.warning("failed to record duplicate-dismissal behandlingshistorik", error=repr(err))
  return {"kind": "allowed", "journal_entry_id": dismissed.get("journal_entry_id"), "transaction_id": dismissed.get("transaction_id")}


# ── The approval doors' result shape ─────────────────────────────────────────────────────────────────────────────


def categorize_input_from_staged(opts: CategorizeMatchedTransactionOpts) -> dict[str, Any]:
  """categorizeInputFromStaged: the staged categorize_transaction as the service's input. Keys the TS left `undefined` are
  left out."""
  duplicate = opts.get("expectedDuplicateJournalEntryId")
  fields = {
    "is_business": opts["category"] != "private",
    "category": opts["category"],
    "vat_treatment": opts.get("vatTreatment"),
    "reverse_charge_kind": opts.get("reverseChargeKind"),
    "vat_amount": opts.get("vatAmount"),
    "account_override": opts.get("accountOverride"),
    "dimensions": opts.get("dimensions"),
    "notes": opts.get("notes"),
    "proposal_id": opts.get("proposalId"),
    "allow_duplicate": opts.get("allowDuplicate"),
    "confirm_foreign_seller_vat": True if opts.get("confirmForeignSellerVat") else None,
    "force": True if duplicate else None,
    "expected_duplicate_journal_entry_id": duplicate or None,
  }
  return {key: value for key, value in fields.items() if value is not None}


def _matched_transaction_options(opts: CategorizeMatchedTransactionOpts, exclude: Mapping[str, Sequence[str]] | None) -> dict[str, Any]:
  """matchedTransactionOptions: the service options (categorize_transaction's keywords) categorize_matched_transaction books
  with. A dry run of the same booking (the filed-momsperiod question of Inkorgen's Bokför valda) takes them from here, so
  it builds the lines the booking posts."""
  options: dict[str, Any] = {"on_booked": "refuse", "exclude": exclude, "load_chart": opts.get("loadChart"), "invoice_match_intercept": False}
  if opts.get("withoutReview"):
    options["without_review"] = True
  if opts.get("expectedDuplicateJournalEntryId"):
    options["force_via"] = "pending_approval"
  # Only with the named kind: the param also reads a missing box off the underlag, and an approval never reads a box anew.
  if opts.get("reverseChargeBoxParam") and opts.get("reverseChargeKind"):
    options["reverse_charge_box_param"] = opts["reverseChargeBoxParam"]
  return options


async def categorize_matched_transaction(
  session: AsyncSession,
  user_id: UUID | str,
  company_id: UUID | str,
  tx_id: str,
  opts: CategorizeMatchedTransactionOpts,
  exclude: Mapping[str, Sequence[str]] | None = None,
) -> CategorizeCoreResult:
  """categorizeMatchedTransaction: book a single bank transaction for the approval doors (the categorize executor and the
  bulk-book-inbox driver): the service, answered in the executor's `{data} | {error, errorCode, status}` shape.

  Raises AccountsNotInChartError so the commit path keeps its release-and-retry recovery, and re-raises a bookkeeping error
  from the engine so commit.ts classifies it as it always has.

  `exclude` is the bulk driver's same-batch siblings `{excludeTransactionIds, excludeJournalEntryIds}`, so distinct
  same-(date, amount) events of one batch never dedupe against one another."""
  outcome = await categorize_transaction(session, user_id, company_id, tx_id, categorize_input_from_staged(opts), **_matched_transaction_options(opts, exclude))
  if not outcome["ok"]:
    return core_result_from_refusal(outcome)
  booked = outcome["booked"]
  return {"data": {"journal_entry_id": booked["journal_entry_id"], "category": booked["category"]}, "checks": booked["checks"]}


def core_result_from_refusal(refusal: Mapping[str, Any]) -> CategorizeCoreResult:
  """coreResultFromRefusal: a refusal in the executor's shape; see categorize_matched_transaction for the two that raise."""
  code, cause, details = refusal["code"], refusal.get("cause"), refusal.get("details") or {}
  if code == "ACCOUNTS_NOT_IN_CHART":
    raise cause if isinstance(cause, AccountsNotInChartError) else AccountsNotInChartError(details.get("account_numbers") or [])
  if code == "TX_CATEGORIZE_JOURNAL_ENTRY_FAILED":
    if cause is not None and is_bookkeeping_error(cause):
      raise cause
    return {"error": error_message(cause) if cause is not None else "Failed to create journal entry", "status": 500}
  entry = get_error_entry(code)
  status = entry.http_status if entry else 400
  candidate = details.get("candidate")
  if code == "TRANSACTION_BOOK_POSSIBLE_DUPLICATE" and candidate:
    # The candidate rides along: the app's approval shows it to the person instead of the agent wording.
    return {
      "error": agent_duplicate_message(candidate, (refusal.get("transaction") or {}).get("currency")),
      "errorCode": code,
      "status": status,
      "data": {"candidate": candidate},
    }
  return {"error": (refusal.get("message") or {}).get("sv") or (entry.message_sv if entry else code), "errorCode": code, "status": status}


# ── Bulk: book N selected Underlag against their matched transactions ─────────────────────────────────────────────


class BulkBookInboxInput(TypedDict):
  item_ids: list[str]
  category: str
  vat_treatment: NotRequired[str | None]
  vat_amount: NotRequired[Any]
  notes: NotRequired[str | None]
  allow_duplicate: NotRequired[bool | None]
  dimensions: NotRequired[dict[str, str] | None]


class BulkBookInboxResult(TypedDict):
  """`warning` rides with a skip of reason filed_vat_period: what the person is asked to confirm."""

  booked: list[dict[str, Any]]
  skipped: list[dict[str, Any]]


type AskFiledVat = Callable[[str, dict[str, Any], dict[str, Any]], Awaitable[Mapping[str, Any] | None]]
"""(transaction id, the booking's categorize input, the options it is booked with) -> the VoucherWarning, or None."""


@dataclass(frozen=True, slots=True)
class BulkBookInboxFiledVatQuestion:
  """The dashboard door's question about a momsdeklaration already filed, asked per underlag before it is booked. An
  underlag whose booking changes the underlag for a filed declaration is held back, skipped with reason filed_vat_period
  and the warning, until the person has confirmed; booked past it, the booking is recorded on its verifikat (`record`,
  called with the verifikat and the warning). The approval executor leaves it off: it has nobody to ask."""

  # The person has read the warning and books anyway.
  confirmed: bool
  ask: AskFiledVat
  record: Callable[[str, Mapping[str, Any]], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class BulkBookInboxFiledVatAskOnly:
  """The same question with nothing booked: every item is prepared as it would be booked and asked, and the ones whose
  booking would change the underlag for a filed declaration come back skipped with the warning."""

  ask: AskFiledVat


def _skip_reason(result: CategorizeCoreResult) -> str:
  code = result.get("errorCode")
  if code in ("PERIOD_LOCKED", "TX_CATEGORIZE_PRIVATE_PERIOD_LOCKED", "NO_OPEN_PERIOD_FOR_DATE"):
    return "no_open_period"
  # A foreign row with no SEK value is not a mapping problem: the repair is fetching its exchange rate.
  if code == "TX_MISSING_SEK_VALUE":
    return "missing_sek_value"
  # A booking review rule matches (accounted#130): a person books it from its review.
  if code in ("TX_CATEGORIZE_REVIEW_REQUIRED", "BOOKING_REVIEW_REQUIRED"):
    return "booking_review_required"
  status = result.get("status")
  if status == 404:
    return "transaction_not_found"
  if status == 409:
    return "already_booked_or_duplicate"
  if status == 400:
    return "no_account_mapping"
  return "error"


async def bulk_book_matched_inbox_items(
  session: AsyncSession,
  user_id: UUID | str,
  company_id: UUID | str,
  input_: BulkBookInboxInput,
  *,
  filed_vat: BulkBookInboxFiledVatQuestion | BulkBookInboxFiledVatAskOnly | None = None,
) -> BulkBookInboxResult:
  """bulkBookMatchedInboxItems: book each selected inbox item against its matched bank transaction with one shared
  category + VAT treatment. Items not found, still mid AI extraction ('processing'), already booked, linked to a
  leverantörsfaktura, or without a matched transaction are skipped, never an error ("Bokför valda hoppar över"); a
  per-item throw (period locked, accounts not in chart) is recorded as a skip with its actionable message. Under reverse
  charge each item books the box its own seller and the category give (ruta 20, 21 or 22), and an item whose box cannot be
  told, or whose reading shows the seller's VAT, is skipped."""
  category = input_["category"]
  notes = input_.get("notes")
  reverse_charge = input_.get("vat_treatment") == "reverse_charge"

  booked: list[dict[str, Any]] = []
  skipped: list[dict[str, Any]] = []

  # Ids booked so far in THIS batch, excluded from each later booking's duplicate guard so two DISTINCT selected
  # movements sharing (date, amount, cash account) don't dedupe against each other's fresh verifikat. Duplicates that
  # existed BEFORE the batch are absent from these lists, so the guard still catches them.
  booked_transaction_ids: list[str] = []
  booked_journal_entry_ids: list[str] = []
  # One read of the company's momskoder for the whole batch, and none unless a reverse-charge item needs it.
  load_chart = chart_vat_treatments_loader(session, company_id)

  def skip(item_id: str, reason: str, detail: str | None = None) -> None:
    skipped.append({"item_id": item_id, "reason": reason, **({"detail": detail} if detail is not None else {})})

  for item_id in input_["item_ids"]:
    item, _ = await _maybe_single(
      session,
      """SELECT id, status, matched_transaction_id, created_journal_entry_id, created_supplier_invoice_id, channel_context, document_id, extracted_data,
                matched_supplier_id
           FROM invoice_inbox_items WHERE id = CAST(:id AS uuid) AND company_id = :c""",
      {"id": item_id, "c": company_id},
    )
    if item is None:
      skip(item_id, "not_found")
      continue
    if item.get("status") == "processing":
      # Staged upload whose deferred AI extraction has not landed: a "try again in a moment" skip.
      skip(item_id, "extraction_in_progress")
      continue
    if item["created_journal_entry_id"]:
      skip(item_id, "already_booked")
      continue
    if item["created_supplier_invoice_id"]:
      skip(item_id, "is_supplier_invoice")
      continue
    if not item["matched_transaction_id"]:
      skip(item_id, "not_matched")
      continue
    matched_tx_id = str(item["matched_transaction_id"])
    # The other half of this purchase (the invoice or the receipt it came with) is booked already: booking this one's row
    # too would book the purchase twice. The detail names that verifikat.
    pair_booked = await refuse_when_pair_booked(session, company_id, item_id)
    if pair_booked:
      skip(item_id, "pair_already_booked", pair_booked["message_sv"])
      continue

    # Omvänd skattskyldighet: the box belongs to this purchase, read off its own seller and the shared category, never to
    # the batch. An underlag that shows the seller's VAT is left out (#94): whether the charge is foreign VAT debited in
    # error is stated per purchase at the single door (crm#1765), never for a batch.
    reverse_charge_kind: str | None = None
    reading = item.get("extracted_data")
    seller_vat = seller_charged_vat(reading if isinstance(reading, Mapping) else None) if reverse_charge else 0
    if seller_vat > 0:
      shown = " ".join(part for part in (intl_decimal(seller_vat), _reading_value(reading, "invoice", "currency")) if part)
      skip(
        item_id,
        "reverse_charge_seller_vat",
        f"Underlaget visar att säljaren har debiterat moms ({shown}). Bokför underlaget för sig: svensk moms som "
        + "ingående moms. Är det utländsk moms som säljaren debiterat felaktigt bokförs köpet med omvänd skattskyldighet "
        + f"på hela beloppet, bekräftat för det köpet ({FOREIGN_SELLER_VAT_FLAG}).",
      )
      continue
    if reverse_charge and category.startswith("expense_"):
      # Goods: every underlag the booking anchors on the row, as the single door reads them. A Swedish VAT number abroad on
      # any of them leaves the goods unboxed.
      try:
        row_sellers = await _row_underlag_sellers(session, company_id, matched_tx_id) if is_reverse_charge_goods(category) else []
      except _UnderlagUnreadError:
        skip(item_id, "error", "Bankradens underlag kunde inte läsas, så momsrutan kan inte avgöras. Försök igen.")
        continue
      box = reverse_charge_box_for(await _inbox_item_seller_region(session, company_id, item), category, [_supplier_of(reading), *row_sellers])
      if not box["ok"]:
        skip(item_id, "reverse_charge_box_unknown", box["messageSv"])
        continue
      reverse_charge_kind = box["kind"]

    # WhatsApp-sourced underlag carry verified human context (representation deltagare + syfte, sender note):
    # threaded into the verifikat description alongside the shared batch note. Answers only, never the photo caption:
    # this loop books without per-item review and the description is immutable under BFL 5 kap.
    channel_notes = render_channel_context_notes(item.get("channel_context"))
    parts = [p for p in ((js_trim(notes) if notes is not None else None), channel_notes) if p]

    booking: CategorizeMatchedTransactionOpts = {
      "category": category,
      "vatTreatment": input_.get("vat_treatment"),
      "reverseChargeKind": reverse_charge_kind,
      "vatAmount": input_.get("vat_amount"),
      "notes": " · ".join(parts) or None,
      "allowDuplicate": input_.get("allow_duplicate"),
      "dimensions": input_.get("dimensions"),
      "loadChart": load_chart,
      "withoutReview": True,
    }
    # Snapshot copies so the guard sees only the prior bookings of this batch.
    exclude = {"excludeTransactionIds": list(booked_transaction_ids), "excludeJournalEntryIds": list(booked_journal_entry_ids)}

    # A booking that changes the underlag for a momsdeklaration already filed waits for the person's word (the dashboard
    # door only). Asked on the confirmed send too, so the booking made past it is known as one.
    warning: Mapping[str, Any] | None = None
    if filed_vat is not None:
      warning = await filed_vat.ask(matched_tx_id, categorize_input_from_staged(booking), _matched_transaction_options(booking, exclude))
      ask_only = isinstance(filed_vat, BulkBookInboxFiledVatAskOnly)
      if warning and (ask_only or not filed_vat.confirmed):  # type: ignore[union-attr]
        skipped.append({"item_id": item_id, "reason": "filed_vat_period", "detail": warning["message_sv"], "warning": warning})
        continue
      if ask_only:
        continue

    # The model's reading of the underlag, taken before the booking.
    extraction_snapshot = await snapshot_inbox_extraction(session, company_id, item)

    try:
      result = await categorize_matched_transaction(session, user_id, company_id, matched_tx_id, booking, exclude)
    except Exception as err:
      # Caught per item (typed bookkeeping errors included) so the batch keeps going; the message carries the
      # actionable detail (e.g. which BAS accounts to activate).
      skip(item_id, "error", error_message(err))
      continue

    if result.get("error"):
      skip(item_id, _skip_reason(result), result["error"])
      continue

    booked_je_id = (result.get("data") or {}).get("journal_entry_id")
    booked_transaction_ids.append(matched_tx_id)
    if booked_je_id:
      booked_journal_entry_ids.append(booked_je_id)
    booked.append({"item_id": item_id, "transaction_id": matched_tx_id, "journal_entry_id": booked_je_id})
    if warning and booked_je_id and isinstance(filed_vat, BulkBookInboxFiledVatQuestion):
      await filed_vat.record(booked_je_id, warning)

    # The bank line's own row came from categorize_matched_transaction; this one records the underlag: booked as read, or
    # with a total that differs. Its guards are the bank line's booking's; the item was checked unbooked above, so
    # already_booked covers both.
    posted_lines = await load_entry_lines(session, company_id, booked_je_id)
    await record_inbox_decision(
      session,
      extraction_snapshot,
      {"journal_entry_id": booked_je_id, "fields": booked_totals(posted_lines) if posted_lines else {}, "lines": posted_lines},
      user_id,
      [passed("already_booked"), *(check for check in result.get("checks") or [] if check["id"] != "already_booked")],
    )

  return {"booked": booked, "skipped": skipped}


# ── The underlag a reverse charge is read on ─────────────────────────────────────────────────────────────────────


class _UnderlagUnreadError(Exception):
  """An underlag read failed ('unread'): never taken as one that shows nothing."""


@dataclass(frozen=True, slots=True)
class _ItemSeller:
  seller: SellerIdentity | None
  region: SellerRegion | None


async def _categorize_underlag_documents(
  session: AsyncSession, company_id: UUID | str, transaction: Mapping[str, Any], input_: Mapping[str, Any], dry_run: bool
) -> tuple[list[dict[str, Any]], DBAPIError | None]:
  """categorizeUnderlagDocuments: the documents ({id, reading}) a single categorize reads as the purchase's underlag, the
  row's own first: on a preview, the row's document; for a reverse charge, also every inbox item's document the booking
  anchors on the verifikat (the item it started from and the items matched to the row, unless another booking took them),
  so none is booked as reverse charge without the caller's word on the seller's VAT. A read that fails is returned, never
  taken as no document."""
  reverse_charge = input_.get("vat_treatment") == "reverse_charge"
  documents: list[dict[str, Any]] = []
  read_error: DBAPIError | None = None

  def add(document_id: Any, reading: Any) -> None:
    if document_id and not any(one["id"] == str(document_id) for one in documents):
      documents.append({"id": str(document_id), "reading": reading})

  if transaction.get("document_id") and (dry_run or reverse_charge):
    doc, read_error = await _maybe_single(
      session,
      "SELECT id, extracted_data FROM document_attachments WHERE id = CAST(:id AS uuid) AND company_id = :c",
      {"id": str(transaction["document_id"]), "c": company_id},
    )
    if doc:
      add(doc["id"], doc["extracted_data"])
  if not reverse_charge:
    return documents, read_error

  unconsumed = "AND company_id = :c AND created_journal_entry_id IS NULL AND created_supplier_invoice_id IS NULL"
  if input_.get("inbox_item_id"):
    item, error = await _maybe_single(
      session,
      f"SELECT document_id, extracted_data FROM invoice_inbox_items WHERE id = CAST(:id AS uuid) {unconsumed}",
      {"id": input_["inbox_item_id"], "c": company_id},
    )
    read_error = read_error or error
    if item:
      add(item["document_id"], item["extracted_data"])
  try:
    async with session.begin_nested():
      matched = (
        await session.execute(
          text(f"SELECT document_id, extracted_data FROM invoice_inbox_items WHERE matched_transaction_id = CAST(:t AS uuid) {unconsumed}"),
          {"t": str(transaction["id"]), "c": company_id},
        )
      ).all()
  except DBAPIError as error:
    return documents, read_error or error
  for document_id, reading in matched:
    add(document_id, reading)
  return documents, read_error


async def _row_underlag_sellers(session: AsyncSession, company_id: UUID | str, transaction_id: str) -> list[SellerIdentity | None]:
  """rowUnderlagSellers: what every underlag on a bank row reads about its seller, as the single door reads them for a
  reverse charge. Raises _UnderlagUnreadError when a read failed."""
  row, error = await _maybe_single(
    session, "SELECT id, document_id FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = :c", {"id": transaction_id, "c": company_id}
  )
  if error:
    raise _UnderlagUnreadError from error
  if row is None:
    return []
  documents, error = await _categorize_underlag_documents(session, company_id, row, {"vat_treatment": "reverse_charge"}, False)
  if error:
    raise _UnderlagUnreadError from error
  return [_supplier_of(one["reading"]) for one in documents]


async def _inbox_item_seller_by_id(session: AsyncSession, company_id: UUID | str, item_id: str) -> _ItemSeller | None:
  """inboxItemSellerById: an inbox item's seller, as read and where it is: the single door's underlag when the bank row has
  no document of its own yet (#94). None for an item of another company or none; raises _UnderlagUnreadError when the read
  failed."""
  item, error = await _maybe_single(
    session,
    "SELECT extracted_data, matched_supplier_id FROM invoice_inbox_items WHERE id = CAST(:id AS uuid) AND company_id = :c",
    {"id": item_id, "c": company_id},
  )
  if error:
    raise _UnderlagUnreadError from error
  if item is None:
    return None
  return _ItemSeller(_supplier_of(item["extracted_data"]), await _inbox_item_seller_region(session, company_id, item))


async def _inbox_item_seller_region(session: AsyncSession, company_id: UUID | str, item: Mapping[str, Any]) -> SellerRegion | None:
  """inboxItemSellerRegion: where an inbox item's seller is: its reading, then a matched supplier card's type (read only
  when the reading says nothing). The one reading both the bulk booking and the single agent/API door use."""
  seller = _supplier_of(item.get("extracted_data"))
  from_reading = purchase_seller_region(seller)
  if from_reading or not item.get("matched_supplier_id"):
    return from_reading
  supplier, _ = await _maybe_single(
    session,
    "SELECT supplier_type FROM suppliers WHERE id = CAST(:id AS uuid) AND company_id = :c",
    {"id": str(item["matched_supplier_id"]), "c": company_id},
  )
  return purchase_seller_region(seller, supplier["supplier_type"] if supplier else None)
