"""Shared core for booking a bank transaction by category (port of src/lib/transactions/categorize-core.ts).

The single implementation behind three callers: the single-transaction approval executor commitCategorizeTransaction
and the bulk-book-inbox executor commitBulkBookInboxItems (lib/pending-operations/commit.ts, agent module), and the
direct UI bulk-book route POST /items/bulk-book of the invoice-inbox extension (purchasing module). It keeps the
VAT/mapping logic, the duplicate guard and the matched-inbox underlag propagation in ONE place: "booking an underlag"
in the Dokumentinkorgen is categorizing the bank transaction it is matched to, and the propagation step attaches the
underlag to the new verifikation (BFL 7 kap) and stamps the inbox item resolved.

Journal entry lines are always SEK (BFL 5 kap 2§) while transaction.amount is in transaction.currency: the SEK
resolution happens inside the mapping builders and create_transaction_journal_entry, never off the raw amount.

The results are `{data}` or `{error, status, errorCode?}` dicts (commit.ts's ExecutorResult). The error texts are
Accounted's, verbatim: they reach approvers through pending-operation results and the bulk-book `detail`.
"""

import calendar
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, NotRequired, TypedDict
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.account_override import apply_account_override, reconcile_rc_basis_with_cost_account
from api.bookkeeping.cancel_orphaned_entry import reverse_orphaned_journal_entry
from api.bookkeeping.category_mapping import build_mapping_result_from_category
from api.bookkeeping.counterparty_templates import upsert_counterparty_template
from api.bookkeeping.mapping_engine import apply_settlement_account
from api.bookkeeping.period_service import get_earliest_fiscal_period_start
from api.bookkeeping.rows import pg_row
from api.bookkeeping.service import TransactionMissingSekValueError, is_bookkeeping_error
from api.bookkeeping.settlement_account import resolve_settlement_account
from api.bookkeeping.transaction_entries import create_transaction_journal_entry
from api.cash_accounts.service import guard_counter_legs
from api.common.errors import get_structured_error
from api.common.format import intl_decimal
from api.common.js_error import error_message, js_str
from api.common.port_stub import PortStub
from api.common.structured_errors import get_error_entry
from api.common.zod import js_trim
from api.companies.entity_type import resolve_company_entity_type
from api.documents.channel_context_notes import render_channel_context_notes
from api.events.bus import event_bus
from api.events.types import TransactionCategorized, event
from api.public_v1 import service as public_v1
from api.transactions import booking_duplicate, skattekonto_tax_double
from api.transactions.inbox_underlag import propagate_underlag_for_booked_transaction
from api.transactions.is_booked import assert_transaction_bookable

log = structlog.get_logger("transactions/categorize-core")

_ORPHAN_CATEGORIZE = "Kategoriseringsverifikation utan transaktionskoppling; automatisk storno misslyckades. Manuell avstämning krävs."


class CategorizeCoreResult(TypedDict, total=False):
  """Structurally commit.ts's ExecutorResult. `errorCode` is the structured-error registry code for `error` when
  the core has one; commit.ts surfaces it as CommitResult.code and persists it in result_data.error_code."""

  data: dict[str, Any]
  error: str
  errorCode: str
  status: int


class CategorizeMatchedTransactionOpts(TypedDict, total=False):
  """category; vatTreatment; reverseChargeKind (ruta 20/21/22, omitted = EU services); vatAmount (the underlag's
  actual VAT, with a rate-based treatment only); notes (appended to the verifikation description); allowDuplicate
  (bypass the booking-time duplicate guard); dimensions (applied to the business lines); accountOverride (an
  explicit business-side account, active in the chart, never with category 'private')."""

  category: str
  vatTreatment: str | None
  reverseChargeKind: str | None
  vatAmount: Any
  notes: str | None
  allowDuplicate: bool | None
  dimensions: dict[str, str] | None
  accountOverride: str | None
  # A bulk door: the person books without seeing this booking's review.
  withoutReview: bool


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


def categorize_input_from_staged(opts: CategorizeMatchedTransactionOpts) -> dict[str, Any]:
  """categorizeInputFromStaged: the staged categorize_transaction as the service's input. Keys the TS left `undefined` are
  left out."""
  fields = {
    "is_business": opts["category"] != "private",
    "category": opts["category"],
    "vat_treatment": opts.get("vatTreatment"),
    "reverse_charge_kind": opts.get("reverseChargeKind"),
    "vat_amount": opts.get("vatAmount"),
    "account_override": opts.get("accountOverride"),
    "dimensions": opts.get("dimensions"),
    "notes": opts.get("notes"),
    "allow_duplicate": opts.get("allowDuplicate"),
  }
  return {key: value for key, value in fields.items() if value is not None}


def _matched_transaction_options(opts: CategorizeMatchedTransactionOpts, exclude: Mapping[str, Sequence[str]] | None) -> dict[str, Any]:
  """matchedTransactionOptions: the service options (categorize_transaction's keywords) categorize_matched_transaction books
  with. A dry run of the same booking (the filed-momsperiod question of Inkorgen's Bokför valda) takes them from here, so
  it builds the lines the booking posts."""
  options: dict[str, Any] = {"on_booked": "refuse", "exclude": exclude, "invoice_match_intercept": False}
  if opts.get("withoutReview"):
    options["without_review"] = True
  return options


def _registry_refusal(code: str) -> CategorizeCoreResult:
  """coreResultFromRefusal: a registry refusal in the executor's shape."""
  entry = get_error_entry(code)
  return {"error": entry.message_sv if entry else code, "errorCode": code, "status": entry.http_status if entry else 400}


# ── Helper: ensure a fiscal period covers the date ──────────────────────────────────────────────────────────────


def fiscal_period_for_date(tx_date: str, fiscal_year_start_month: int) -> dict[str, str]:
  """ensureFiscalPeriod's räkenskapsår for a date (categorize-core.ts and the categorize route, the same lines): the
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
  """ensureFiscalPeriod: True when an open period covers the date, or the date predates the company's first period
  (#1825: never mint a pre-registration year; the pre-FY clamp in create_transaction_journal_entry books it on the
  first fiscal year's first day). Otherwise the räkenskapsår holding the date is upserted, on Accounted's conflict
  target (user_id, period_start, period_end), which no unique constraint matches since the multi-tenant refactor:
  Postgres refuses the statement (42P10) and the answer is False, as in Accounted (DECISIONS)."""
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

  earliest = await get_earliest_fiscal_period_start(session, company_id)
  if earliest and tx_date < earliest:
    return True

  bounds = fiscal_period_for_date(tx_date, fiscal_year_start_month)
  period_start, period_end, name = bounds["period_start"], bounds["period_end"], bounds["name"]
  try:
    async with session.begin_nested():
      await session.execute(
        text("""
          INSERT INTO fiscal_periods (user_id, company_id, name, period_start, period_end)
          VALUES (:u, :c, :n, CAST(CAST(:s AS text) AS date), CAST(CAST(:e AS text) AS date))
          ON CONFLICT (user_id, period_start, period_end)
          DO UPDATE SET company_id = EXCLUDED.company_id, name = EXCLUDED.name
        """),
        {"u": user_id, "c": company_id, "n": name, "s": period_start, "e": period_end},
      )
  except DBAPIError as e:
    log.error("Failed to create fiscal period:", error=str(e.orig))  # noqa: TRY400 - logged as the TS log.error did
    return False
  return True


# ── Single booking ──────────────────────────────────────────────────────────────────────────────────────────────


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


async def _company_settings(session: AsyncSession, company_id: UUID | str) -> dict[str, Any] | None:
  """`.from('company_settings').select('entity_type, fiscal_year_start_month, vat_registered').single()`'s data."""
  try:
    async with session.begin_nested():
      rows = (
        (
          await session.execute(
            text("SELECT entity_type, fiscal_year_start_month, vat_registered FROM company_settings WHERE company_id = :c"), {"c": company_id}
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError:
    return None
  return dict(rows[0]) if len(rows) == 1 else None


async def _cas_update(
  session: AsyncSession, company_id: UUID | str, tx_id: str, values: dict[str, Any], expected_pointer: str | None
) -> tuple[list[dict[str, Any]] | None, DBAPIError | None]:
  """The guarded update: on the observed pointer (the stale one at a reversed verifikat, or NULL)."""
  pointer = "journal_entry_id = CAST(:expected AS uuid)" if expected_pointer else "journal_entry_id IS NULL"
  try:
    async with session.begin_nested():
      rows = (
        (
          await session.execute(
            text(
              f"""UPDATE transactions SET is_business = :b, category = :cat, is_ignored = false, journal_entry_id = CAST(:je AS uuid)
                  WHERE id = CAST(:id AS uuid) AND company_id = :c AND {pointer} RETURNING *"""
            ),
            {
              "b": values["is_business"],
              "cat": values["category"],
              "je": values["journal_entry_id"],
              "id": tx_id,
              "c": company_id,
              "expected": expected_pointer,
            },
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError as e:
    return None, e
  return [pg_row(r) for r in rows], None


async def categorize_matched_transaction(
  session: AsyncSession,
  user_id: UUID | str,
  company_id: UUID | str,
  tx_id: str,
  opts: CategorizeMatchedTransactionOpts,
  exclude: Mapping[str, Sequence[str]] | None = None,
) -> CategorizeCoreResult:
  """categorizeMatchedTransaction: book one bank transaction by category. Creates the verifikation, marks the
  transaction booked, propagates any matched invoice-inbox underlag onto the new entry and records the counterparty
  template. `{data}` on success, `{error, status}` on a recoverable failure (404 missing tx, 409 already booked /
  possible duplicate, 400 no mapping, 500 DB). Raises only typed bookkeeping errors (AccountsNotInChartError among
  them) so the caller's recover-and-retry path stays intact.

  `exclude` is the bulk driver's same-batch siblings `{excludeTransactionIds, excludeJournalEntryIds}`, so distinct
  same-(date, amount) events of one batch never dedupe against one another."""
  category = opts["category"]
  vat_treatment = opts.get("vatTreatment")
  reverse_charge_kind = opts.get("reverseChargeKind")
  vat_amount = opts.get("vatAmount")
  notes = opts.get("notes")
  allow_duplicate = opts.get("allowDuplicate")
  dimensions = opts.get("dimensions")
  account_override = opts.get("accountOverride")

  # The junction rows ride along on the same read: a row bulk-booked into a samlingsverifikat or split over several
  # verifikat (1:N, #1553) carries journal_entry_id = NULL, and the pointer alone would let it be booked twice.
  transaction_row = await _transaction_with_links(session, company_id, tx_id)
  if transaction_row is None:
    return {"error": "Transaction not found: it may have been deleted.", "status": 404}
  junction_links = transaction_row.pop("transaction_voucher_links")
  transaction = transaction_row
  # Booked when the pointer or a bank_line link names a posted verifikat; a stale pointer or link at a 'reversed'
  # entry does not block re-categorization (#988). The CAS below uses the observed stale pointer.
  bookable = await assert_transaction_bookable(
    session,
    company_id,
    {
      "id": tx_id,
      "journal_entry_id": transaction.get("journal_entry_id"),
      "transaction_voucher_links": junction_links if isinstance(junction_links, list) else [],
    },
  )
  if not bookable["ok"]:
    return _registry_refusal(bookable["code"])

  # Booking-time duplicate guard, parity with the /categorize route. Fail closed; the caller re-runs with
  # allowDuplicate=True after the user confirms a genuinely separate event. A detection error fails open.
  target = booking_duplicate.booking_target(transaction)
  if allow_duplicate is not True:
    dup = None
    try:
      dup = await booking_duplicate.detect_booking_duplicate(session, company_id, target, exclude)
    except Exception as err:
      log.warning("booking-time duplicate detection failed (continuing)", error=repr(err))
    if dup:
      # The candidate rides along: the app's approval shows it to the person instead of the agent wording.
      refusal = _registry_refusal("TRANSACTION_BOOK_POSSIBLE_DUPLICATE")
      return {**refusal, "error": agent_duplicate_message(dup, transaction.get("currency")), "data": {"candidate": dup}}
  else:
    # Booking over a possible double-booking leaves a durable behandlingshistorik record (BFNAR 2013:2 p. 9.16);
    # best-effort, never blocking a legitimate booking.
    try:
      dismissed = await booking_duplicate.detect_booking_duplicate(session, company_id, target, exclude)
      if dismissed:
        await booking_duplicate.record_duplicate_dismissal(
          session, company_id, user_id, tx_id, booking_duplicate.dismissal_payload(tx_id, dismissed, "allow_duplicate")
        )
    except Exception as log_err:
      log.warning("failed to record duplicate-dismissal behandlingshistorik", error=repr(log_err))

  is_business = category != "private"

  settings = await _company_settings(session, company_id)
  entity_type = await resolve_company_entity_type(session, company_id, settings.get("entity_type") if settings else None)
  fiscal_year_start_month = (settings or {}).get("fiscal_year_start_month") or 1

  # A non-registered company books no moms line; the flag is passed as loaded.
  mapping_result: dict[str, Any] = dict(
    build_mapping_result_from_category(
      category,
      transaction,
      is_business,
      entity_type,
      vat_treatment,
      vat_amount,
      (settings or {}).get("vat_registered"),
      reverse_charge_kind,  # type: ignore[arg-type]
    )
  )
  settlement_account = await resolve_settlement_account(session, company_id, transaction.get("cash_account_id"), log, transaction.get("currency"))
  mapping_result = dict(apply_settlement_account(mapping_result, settlement_account))  # type: ignore[arg-type]
  # Re-validated here, not only at staging: the account can be deactivated between MCP staging and approval.
  if account_override:
    if not is_business:
      return {"error": 'account_override kan inte kombineras med category "private".', "status": 400}
    try:
      mapping_result = await apply_account_override(
        session,
        company_id,  # type: ignore[arg-type]
        account_override,
        transaction["amount"],
        mapping_result,
        # Explicit VAT intent: a stated treatment or an underlag vat_amount. Without it the override books gross.
        vat_treatment is not None or vat_amount is not None,
      )
    except Exception as err:
      return {"error": error_message(err) if isinstance(err, Exception) else "account_override failed", "status": 400}
    # Bridge until banking.delta.17 ports head's reconcileRcBasisWithChart call: applyAccountOverride no longer
    # settles the reverse-charge basis pair itself (account-override.ts at f55bc8614).
    override_treatment = (
      await session.execute(
        text("SELECT default_vat_treatment FROM chart_of_accounts WHERE company_id = :c AND account_number = :n"),
        {"c": company_id, "n": account_override},
      )
    ).scalar_one_or_none()
    mapping_result = reconcile_rc_basis_with_cost_account(mapping_result, transaction["amount"], account_override, override_treatment)
  if dimensions and len(dimensions) > 0:
    mapping_result["dimensions"] = dimensions

  if not mapping_result.get("debit_account") or not mapping_result.get("credit_account"):
    return {"error": f'No account mapping for category "{category}" with entity type "{entity_type}".', "status": 400}

  # #1643 problem 4: never book the COUNTER leg onto an orphaned cash-account ledger or a twin ledger of the
  # transaction's own bank account; a twin that is merely the stale BANK leg is rewritten to the settlement account.
  guarded = await guard_counter_legs(session, company_id, mapping_result, settlement_account, transaction.get("cash_account_id"))
  if guarded["refusedLedger"]:
    return {
      "error": (
        f"Motkontot {guarded['refusedLedger']} är ett bankkonto som hör till transaktionens eget konto eller till en frånkopplad "
        + "bankanslutning och kan inte användas. Välj ett intäkts- eller kostnadskonto i stället."
      ),
      "status": 400,
    }
  mapping_result = guarded["mappingResult"]

  await ensure_fiscal_period(session, user_id, company_id, transaction["date"], fiscal_year_start_month)

  # #1661: a private marking books eget uttag/insättning, so a locked period refuses it; pre-check so the refusal
  # names the ignore path.
  if not is_business:
    private_lock = await public_v1.check_period_lock(session, company_id, transaction["date"])
    if private_lock.get("locked"):
      log.warning(
        "private marking refused: period is locked", txId=tx_id, companyId=str(company_id), date=transaction["date"], reason=private_lock.get("reason")
      )
      entry = get_error_entry("TX_CATEGORIZE_PRIVATE_PERIOD_LOCKED")
      return {
        "error": entry.message_sv if entry else "Perioden är låst. Ignorera raden i stället om den inte är en affärshändelse.",
        "errorCode": "TX_CATEGORIZE_PRIVATE_PERIOD_LOCKED",
        "status": 400,
      }

  journal_entry_id: str | None = None
  try:
    journal_entry = await create_transaction_journal_entry(session, company_id, user_id, transaction, mapping_result, notes)
    if journal_entry:
      journal_entry_id = str(journal_entry["id"])
  except TransactionMissingSekValueError as err:
    # Agent feedback seq 887729: a foreign row with no SEK value would post the foreign figure as kronor. A coded refusal,
    # not a rethrow the approval executor would turn into an uncoded one.
    log.warning("categorize refused: foreign transaction has no SEK value", txId=tx_id, currency=transaction.get("currency"))
    return _registry_refusal(err.code)
  except Exception as err:
    if is_bookkeeping_error(err):
      raise
    log.error("Failed to create journal entry:", error=repr(err))  # noqa: TRY400 - logged as the TS log.error did
    return {"error": error_message(err) if isinstance(err, Exception) else "Failed to create journal entry", "status": 500}

  # A null entry without a throw: no OPEN period covers the date and the pre-FY clamp does not apply. Fail closed
  # (#1947) BEFORE the update, so the row never reads as categorized-but-unbooked.
  if not journal_entry_id:
    verdict = await public_v1.check_period_lock(session, company_id, transaction["date"])
    if verdict.get("locked"):
      code = "PERIOD_LOCKED" if is_business else "TX_CATEGORIZE_PRIVATE_PERIOD_LOCKED"
    else:
      code = "NO_OPEN_PERIOD_FOR_DATE"
    log.warning(
      "journal entry refused: no open fiscal period for date", txId=tx_id, companyId=str(company_id), date=transaction["date"], reason=verdict.get("reason")
    )
    entry = get_error_entry(code)
    return {
      "error": entry.message_sv if entry else "Det finns ingen öppen räkenskapsperiod som täcker transaktionsdatumet.",
      "errorCode": code,
      "status": 400,
    }

  update_result, update_error = await _cas_update(
    session,
    company_id,
    tx_id,
    {"is_business": is_business, "category": category, "journal_entry_id": journal_entry_id},
    transaction.get("journal_entry_id"),
  )

  if update_error is not None:
    log.error("Failed to update transaction:", error=str(update_error.orig))
    await reverse_orphaned_journal_entry(session, company_id, user_id, journal_entry_id, _ORPHAN_CATEGORIZE)
    structured = get_structured_error(update_error)
    if structured.code == "TX_CATEGORIZE_IGNORED_CONFLICT":
      return {"error": structured.message_sv, "status": 409}
    return {"error": "Failed to update transaction", "status": 500}

  if not update_result:
    await reverse_orphaned_journal_entry(session, company_id, user_id, journal_entry_id, _ORPHAN_CATEGORIZE)
    return {"error": "Transaction was categorized by another request.", "status": 409}

  updated_transaction = update_result[0]

  # Propagate the underlag of matched invoice-inbox items onto the new verifikation and stamp them consumed (BFL 7
  # kap). Best-effort inside: the verifikation is already posted.
  await propagate_underlag_for_booked_transaction(session, company_id, tx_id, journal_entry_id)

  try:
    await upsert_counterparty_template(session, company_id, transaction, mapping_result, "user_approved")
  except Exception:  # non-critical, as the TS swallowed it
    pass

  vat_lines = mapping_result.get("vat_lines") or []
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

  return {"data": {"journal_entry_id": journal_entry_id, "category": category}}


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


async def _inbox_item(session: AsyncSession, company_id: UUID | str, item_id: str) -> dict[str, Any] | None:
  try:
    async with session.begin_nested():
      row = (
        (
          await session.execute(
            text(
              """SELECT id, status, matched_transaction_id, created_journal_entry_id, created_supplier_invoice_id, channel_context
                 FROM invoice_inbox_items WHERE id = CAST(:id AS uuid) AND company_id = :c"""
            ),
            {"id": item_id, "c": company_id},
          )
        )
        .mappings()
        .one_or_none()
      )
  except DBAPIError:
    return None
  return pg_row(row) if row else None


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
  per-item throw (period locked, accounts not in chart) is recorded as a skip with its actionable message."""
  item_ids = input_["item_ids"]
  category = input_["category"]
  notes = input_.get("notes")

  booked: list[dict[str, Any]] = []
  skipped: list[dict[str, Any]] = []

  # Ids booked so far in THIS batch, excluded from each later booking's duplicate guard so two DISTINCT selected
  # movements sharing (date, amount, cash account) don't dedupe against each other's fresh verifikat. Duplicates that
  # existed BEFORE the batch are absent from these lists, so the guard still catches them.
  booked_transaction_ids: list[str] = []
  booked_journal_entry_ids: list[str] = []

  for item_id in item_ids:
    item = await _inbox_item(session, company_id, item_id)
    if item is None:
      skipped.append({"item_id": item_id, "reason": "not_found"})
      continue
    if item.get("status") == "processing":
      # Staged upload whose deferred AI extraction has not landed: a "try again in a moment" skip.
      skipped.append({"item_id": item_id, "reason": "extraction_in_progress"})
      continue
    if item["created_journal_entry_id"]:
      skipped.append({"item_id": item_id, "reason": "already_booked"})
      continue
    if item["created_supplier_invoice_id"]:
      skipped.append({"item_id": item_id, "reason": "is_supplier_invoice"})
      continue
    if not item["matched_transaction_id"]:
      skipped.append({"item_id": item_id, "reason": "not_matched"})
      continue

    # WhatsApp-sourced underlag carry verified human context (representation deltagare + syfte, sender note):
    # threaded into the verifikat description alongside the shared batch note. Answers only, never the photo caption:
    # this loop books without per-item review and the description is immutable under BFL 5 kap.
    channel_notes = render_channel_context_notes(item.get("channel_context"))
    parts = [p for p in ((js_trim(notes) if notes is not None else None), channel_notes) if p]
    item_notes = " · ".join(parts) or None

    matched_tx_id = str(item["matched_transaction_id"])
    booking: CategorizeMatchedTransactionOpts = {
      "category": category,
      "vatTreatment": input_.get("vat_treatment"),
      "vatAmount": input_.get("vat_amount"),
      "notes": item_notes,
      "allowDuplicate": input_.get("allow_duplicate"),
      "dimensions": input_.get("dimensions"),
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

    try:
      result = await categorize_matched_transaction(session, user_id, company_id, matched_tx_id, booking, exclude)
    except Exception as err:
      # Caught per item (typed bookkeeping errors included) so the batch keeps going; the message carries the
      # actionable detail (e.g. which BAS accounts to activate).
      skipped.append({"item_id": item_id, "reason": "error", "detail": error_message(err)})
      continue

    if result.get("error"):
      skipped.append({"item_id": item_id, "reason": _skip_reason(result), "detail": result["error"]})
      continue

    booked_je_id = (result.get("data") or {}).get("journal_entry_id")
    booked_transaction_ids.append(matched_tx_id)
    if booked_je_id:
      booked_journal_entry_ids.append(booked_je_id)
    booked.append({"item_id": item_id, "transaction_id": matched_tx_id, "journal_entry_id": booked_je_id})
    if warning and booked_je_id and isinstance(filed_vat, BulkBookInboxFiledVatQuestion):
      await filed_vat.record(booked_je_id, warning)

  return {"booked": booked, "skipped": skipped}


async def categorize_transaction(
  session: AsyncSession,
  user_id: UUID | str,
  company_id: UUID | str,
  tx_id: str,
  input_: Mapping[str, Any],
  *,
  on_booked: str,
  dry_run: bool = False,
  invoice_match_intercept: bool = True,
  reverse_charge_box_param: str | None = None,
) -> dict[str, Any]:
  """categorizeTransaction: `{ok: True, dryRun: False, booked: {journal_entry_id, ...}}`, a dry-run preview, or a
  refusal `{ok: False, code, details?, message?: {sv, en?}}`. Stub (PLAN 4.10), needed by platform.tests.04; banking.delta.17 ports it."""
  raise PortStub("src/lib/transactions/categorize-core.ts:categorizeTransaction")
