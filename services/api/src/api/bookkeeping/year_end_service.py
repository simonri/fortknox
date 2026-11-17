"""Year-end closing (port of lib/core/bookkeeping/year-end-service.ts, whole; ported early by bookkeeping.api.01):
readiness validation, the preview, the close itself and the next year's opening balances.

Its same-module closure is ported with it (api.bookkeeping.kontantmetod_cutoff, prior_result, result_appropriation,
opening_balance_split, period_service.create_next_period, journal_rpc.detect_voucher_gaps). The trial balance, the
continuity check, the reskontra as-of helpers (reports), the currency revaluation and the dimension carry (ledger)
are other modules' and called through their stubs until those land (RULINGS 14).

Amounts are the TS's doubles; the blocker and warning strings are Swedish and render verbatim in the bokslut wizard,
numbers printed as JS prints them. The thrown errors keep the TS's English keywords the route maps.
"""

# ruff: noqa: TRY400 - log.error is the TS log.error, logged without a traceback
# ruff: noqa: E501 - the Swedish blocker and warning texts are kept on one line, verbatim from the TS

import math
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import engine, journal_rpc
from api.bookkeeping.kontantmetod_cutoff import (
  assess_kontantmetod_cutoff,
  is_kontantmetod_cutoff_suspended,
  kontantmetod_cutoff_suspended_message_sv,
  undated_settlements_note,
)
from api.bookkeeping.opening_balance_split import build_opening_balance_lines, fetch_object_closing_balances
from api.bookkeeping.period_service import close_period, count_unbooked_in_period, create_next_period, fetch_period, find_next_period, lock_period
from api.bookkeeping.prior_result import over_disposed_amount, prior_result_carry, result_account_leftover, result_account_residual
from api.bookkeeping.result_appropriation import generate_result_appropriation, preview_result_appropriation
from api.bookkeeping.rows import pg_error_message, pg_row
from api.bookkeeping.service import BookkeepingDatabaseError
from api.common.dates import today_iso_utc
from api.common.format import format_currency
from api.common.js_error import UNDEFINED
from api.common.js_json import js_number
from api.common.port_stub import PortStub
from api.companies.entity_type import ENTITY_TYPES, resolve_company_entity_type, result_closing_accounts
from api.currency import revaluation
from api.events.bus import event_bus
from api.events.types import PeriodYearClosed, event
from api.money import round_ore_double
from api.reports import service as reports

log = structlog.get_logger("year-end-service")

ORE_TOLERANCE = 0.005


class YearEndError(Exception):
  """A year-end step refused (the TS's `throw new Error(message)`); the route matches its English keywords."""


def _num(value: Any) -> float:
  """`Number(x)` of a report amount (a number, a Decimal or numeric text); 0 for null."""
  if value is None:
    return 0.0
  try:
    return float(value)
  except (TypeError, ValueError):
    return math.nan


def _js(value: Any) -> str:
  """`${n}` of a number."""
  return js_number(_num(value))


async def _one(session: AsyncSession, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
  """A `.single()` / `.maybeSingle()` read whose error the TS left unread: the row, or None (none, several, or a
  refused query)."""
  try:
    async with session.begin_nested():
      rows = (await session.execute(text(sql), params)).mappings().all()
  except DBAPIError:
    return None
  return pg_row(rows[0]) if len(rows) == 1 else None


async def _count(session: AsyncSession, sql: str, params: dict[str, Any]) -> int | None:
  """A `count: 'exact', head: true` read: the count, or None when the query was refused."""
  try:
    async with session.begin_nested():
      return int((await session.execute(text(sql), params)).scalar_one())
  except DBAPIError:
    return None


async def _all(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]] | None:
  try:
    async with session.begin_nested():
      return [pg_row(r) for r in (await session.execute(text(sql), params)).mappings().all()]
  except DBAPIError:
    return None


def _reraise_stub(err: BaseException) -> None:
  """A check the TS guarded with try/catch still surfaces another module's missing port: a PortStub is not a failed
  lookup to log and step over."""
  if isinstance(err, PortStub):
    raise err


# ── validateYearEndReadiness ───────────────────────────────────────────────────────────────────────────────────────


async def validate_year_end_readiness(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, fiscal_period_id: str) -> dict[str, Any]:
  """YearEndValidation {ready, blockers, errors, warnings, draftCount, voucherGaps, unexplainedGaps,
  sequenceMismatches, trialBalanceBalanced, unbookedTransactionCount}: whether the period is ready for year-end
  closing. Each blocker carries a stable code (YearEndBlockerCode); `errors` mirrors their messages."""
  company = str(company_id)
  blockers: list[dict[str, str]] = []
  warnings: list[str] = []

  period = await fetch_period(session, company_id, fiscal_period_id)
  if period is None:
    not_found = [{"code": "PERIOD_NOT_FOUND", "message": "Räkenskapsperioden hittades inte"}]
    return {
      "ready": False,
      "blockers": not_found,
      "errors": [b["message"] for b in not_found],
      "warnings": [],
      "draftCount": 0,
      "voucherGaps": [],
      "unexplainedGaps": [],
      "sequenceMismatches": [],
      "trialBalanceBalanced": False,
    }
  period_id = period["id"]

  # The period must have ended (BFNAR 2017:3 / ÅRL 2:1).
  if period["period_end"] > today_iso_utc():
    blockers.append({"code": "PERIOD_NOT_ENDED", "message": "Perioden kan inte stängas: slutdatumet har inte passerat ännu"})

  if period["is_closed"]:
    blockers.append({"code": "PERIOD_ALREADY_CLOSED", "message": "Perioden är redan stängd"})

  # The close posts INTO this period and locks it itself: a lock taken beforehand only surfaces at commit.
  if not period["is_closed"] and period["locked_at"]:
    blockers.append(
      {
        "code": "PERIOD_LOCKED",
        "message": "Perioden är låst: lås upp den först. Bokslutet bokför bokslutsverifikationen i perioden och låser den sedan självt",
      }
    )

  if period["closing_entry_id"]:
    blockers.append({"code": "CLOSING_ENTRY_EXISTS", "message": "Bokslutsverifikation finns redan för perioden"})

  params = {"c": company, "p": period_id}
  draft_count = await _count(
    session, "SELECT count(*) FROM journal_entries WHERE company_id = :c AND fiscal_period_id = CAST(:p AS text)::uuid AND status = 'draft'", params
  )
  drafts = draft_count or 0
  if drafts > 0:
    blockers.append({"code": "DRAFT_ENTRIES", "message": f"{drafts} utkast måste bokföras eller raderas innan bokslut"})

  # Voucher continuity across all series.
  voucher_gaps: list[dict[str, Any]] = []
  series_rows = await _all(session, "SELECT voucher_series FROM voucher_sequences WHERE company_id = :c AND fiscal_period_id = CAST(:p AS text)::uuid", params)
  series_to_check = [r["voucher_series"] for r in series_rows] if series_rows else ["A"]
  for series in series_to_check:
    try:
      gaps = await journal_rpc.detect_voucher_gaps(session, company_id, period_id, series)
    except journal_rpc.RpcError:
      gaps = []
    voucher_gaps.extend({**gap, "series": series} for gap in gaps)

  # Unexplained gaps block year-end (BFNAR 2013:2 punkt 5.8).
  unexplained_gaps: list[dict[str, Any]] = []
  if voucher_gaps:
    explanations = await _all(
      session,
      "SELECT voucher_series, gap_start, gap_end FROM voucher_gap_explanations WHERE company_id = :c AND fiscal_period_id = CAST(:p AS text)::uuid",
      params,
    )
    explained = {f"{e['voucher_series']}:{e['gap_start']}:{e['gap_end']}" for e in explanations or []}
    for gap in voucher_gaps:
      if f"{gap['series']}:{gap['gap_start']}:{gap['gap_end']}" in explained:
        warnings.append(f"Verifikationsnummerglapp i serie {gap['series']} ({gap['gap_start']}-{gap['gap_end']}): dokumenterat")
      else:
        unexplained_gaps.append(gap)
        blockers.append(
          {
            "code": "UNEXPLAINED_VOUCHER_GAP",
            "message": f"Oförklarat verifikationsnummerglapp i serie {gap['series']}: {gap['gap_start']}-{gap['gap_end']}",
          }
        )

  # Sequence counter reconciliation.
  sequence_mismatches: list[dict[str, Any]] = []
  for row in series_rows or []:
    series = row["voucher_series"]
    series_params = {**params, "s": series}
    seq = await _one(
      session,
      "SELECT last_number FROM voucher_sequences WHERE company_id = :c AND fiscal_period_id = CAST(:p AS text)::uuid AND voucher_series = :s",
      series_params,
    )
    top = await _one(
      session,
      """
        SELECT voucher_number FROM journal_entries
         WHERE company_id = :c AND fiscal_period_id = CAST(:p AS text)::uuid AND voucher_series = :s AND status != 'draft'
         ORDER BY voucher_number DESC NULLS FIRST LIMIT 1
      """,
      series_params,
    )
    sequence_counter = seq["last_number"] if seq is not None and seq["last_number"] is not None else 0
    actual_max = top["voucher_number"] if top is not None and top["voucher_number"] is not None else 0
    if sequence_counter != actual_max:
      sequence_mismatches.append({"series": series, "sequenceCounter": sequence_counter, "actualMax": actual_max})
      if sequence_counter < actual_max:
        blockers.append(
          {
            "code": "SEQUENCE_COUNTER_BEHIND",
            "message": f"Nummerserien i serie {series} stämmer inte: räknaren står på {sequence_counter} men högsta verifikationsnummer är {actual_max}",
          }
        )
      else:
        warnings.append(
          f"Nummerräknaren ligger före bokförda verifikationer i serie {series}: räknare={sequence_counter}, högsta verifikationsnummer={actual_max}"
        )

  # The trial balance is balanced.
  trial_balance = await reports.generate_trial_balance(session, company_id, period_id, closing_entry="include")
  trial_balance_balanced = bool(trial_balance["isBalanced"])
  if not trial_balance_balanced:
    blockers.append(
      {
        "code": "TRIAL_BALANCE_UNBALANCED",
        "message": f"Råbalansen balanserar inte: debet={_js(trial_balance['totalDebit'])}, kredit={_js(trial_balance['totalCredit'])}",
      }
    )

  # The "årets resultat" account holds only this year's result (PostHog PH 120 / PH 108). Fails open (logged).
  tb_rows = trial_balance["rows"]
  candidates = list(dict.fromkeys(result_closing_accounts(t)["closing"] for t in ENTITY_TYPES if result_closing_accounts(t)["priorYearCarry"]))
  if not period["closing_entry_id"] and any(
    result_account_leftover(tb_rows, str(account)) != 0 or result_account_residual(tb_rows, str(account)) != 0 for account in candidates
  ):
    try:
      form_settings = await _one(session, "SELECT entity_type FROM company_settings WHERE company_id = :c", params)
      entity_type = await resolve_company_entity_type(session, company_id, form_settings["entity_type"] if form_settings else None)
      carry = await prior_result_carry(session, company_id, period, entity_type)
      if carry is not None and carry.remaining != 0:
        blockers.append(
          {
            "code": "PRIOR_RESULT_NOT_DISPOSED",
            "message": (
              f"Konto {carry.result_account} {carry.result_account_name} bär fortfarande {format_currency(abs(carry.remaining))} från föregående års resultat. "
              + f"Flytta det till {carry.prior_result_account} eller {carry.retained_account} (resultatdisposition) innan bokslutet, annars räknas det in i årets resultat."
            ),
          }
        )
      # The other way round: the prior result moved off more than it was (SIE-migrated aktiebolag, 2026-09-29).
      excess = over_disposed_amount(carry.over_moved, result_account_residual(tb_rows, carry.result_account)) if carry is not None else 0
      if carry is not None and excess != 0:
        amount = format_currency(abs(excess))
        disposition_accounts = f"{carry.prior_result_account} eller {carry.retained_account}"
        # A profit moved off too often leaves a debit, credited back; a loss the other way.
        debit, credit = (disposition_accounts, carry.result_account) if excess < 0 else (carry.result_account, disposition_accounts)
        blockers.append(
          {
            "code": "PRIOR_RESULT_OVER_DISPOSED",
            "message": (
              f"Från konto {carry.result_account} {carry.result_account_name} har {amount} mer än föregående års resultat förts bort (verifikat {', '.join(carry.moved_by)}). "
              + f"Boka en rättelse daterad i räkenskapsåret, senast {period['period_end']}, som för tillbaka {amount} till {carry.result_account} från {disposition_accounts}, där beloppet bokades för mycket (debet {debit}, kredit {credit}). "
              + "Annars stämmer årets resultat i balansräkningen inte med resultaträkningen."
            ),
          }
        )
    except Exception as err:
      _reraise_stub(err)
      log.warning(
        "year-end: prior-result check skipped",
        operation="year_end.prior_result_check",
        companyId=company,
        entityType="fiscal_period",
        entityId=str(fiscal_period_id),
        message=str(err),
      )

  entry_count = await _count(
    session, "SELECT count(*) FROM journal_entries WHERE company_id = :c AND fiscal_period_id = CAST(:p AS text)::uuid AND status = 'posted'", params
  )
  if (entry_count or 0) == 0:
    warnings.append("Inga bokförda verifikationer i perioden")

  # Foreign-currency items open on balansdagen (ÅRL 4 kap. 13 §): only a revaluation dated ON balansdagen discharges
  # the duty. Both states are warnings: the close runs the revaluation itself in step 2.
  balansdagen_reval_count = await _count(
    session,
    """
      SELECT count(*) FROM journal_entries
       WHERE company_id = :c AND fiscal_period_id = CAST(:p AS text)::uuid AND source_type = 'currency_revaluation' AND status = 'posted'
         AND entry_date = CAST(:d AS text)::date
    """,
    {**params, "d": period["period_end"]},
  )
  try:
    open_fx = await _count_open_fx_items_at_balansdagen(session, company_id, period["period_end"])
    if open_fx["unconverted"] > 0:
      warnings.append(
        f"{open_fx['unconverted']} post(er) i utländsk valuta var öppna på balansdagen {period['period_end']} men saknar valutakurs: de kan inte värderas till balansdagskurs (ÅRL 4 kap. 13 §) och utelämnas ur omvärderingen. Registrera kursen på fakturan."
      )
    if open_fx["revaluable"] > 0 and (balansdagen_reval_count or 0) == 0:
      warnings.append(
        f"{open_fx['revaluable']} post(er) i utländsk valuta var öppna på balansdagen {period['period_end']} och har inte omvärderats till balansdagskurs (ÅRL 4 kap. 13 §)"
      )
  except Exception as err:
    _reraise_stub(err)
    # A failed lookup must not read as "no FX exposure".
    log.error(
      "year-end: could not measure open FX items at balansdagen",
      error=str(err),
      operation="year_end.fx_readiness",
      companyId=company,
      entityType="fiscal_period",
      entityId=str(fiscal_period_id),
    )
    warnings.append("Kontrollen av öppna poster i utländsk valuta (ÅRL 4 kap. 13 §) kunde inte genomföras: stäm av dem manuellt innan bokslut")

  # The continuity_verified flag from the prior year-end.
  if period["continuity_verified"] is False:
    blockers.append({"code": "CONTINUITY_MISMATCH", "message": "IB/UB-kontinuiteten stämmer inte för perioden: åtgärda avvikelserna innan bokslut"})

  # The next period: reused when it exists, but one with opening balances already booked blocks.
  next_period = await find_next_period(session, company_id, period_id)
  if next_period is not None:
    if next_period["opening_balance_entry_id"]:
      blockers.append({"code": "NEXT_PERIOD_HAS_IB", "message": "Nästa räkenskapsperiod har redan ingående balanser bokförda"})
    else:
      warnings.append("Nästa räkenskapsperiod finns redan: ingående balanser bokförs i den")

  # Kontantmetoden is a legal hard gate (BFL 5 kap 2 §), not for a closed period (nothing can be posted into it).
  if not period["is_closed"]:
    try:
      try:
        async with session.begin_nested():
          settings_rows = (
            (await session.execute(text("SELECT accounting_method, entity_type FROM company_settings WHERE company_id = :c"), params)).mappings().all()
          )
      except DBAPIError as e:
        raise YearEndError(pg_error_message(e)) from e
      settings = pg_row(settings_rows[0]) if len(settings_rows) == 1 else None
      if len(settings_rows) > 1:
        raise YearEndError("JSON object requested, multiple (or no) rows returned")

      if settings is not None and settings["accounting_method"] == "cash":
        # #3440: while the cut-off is suspended the blocker stays, but no message may send the user to post it.
        suspended = is_kontantmetod_cutoff_suspended()
        if next_period is None:
          blockers.append(
            {
              "code": "KONTANTMETOD_CUTOFF_REQUIRED",
              "message": (
                f"Kontantmetodens bokslutsavgränsning kan inte bedömas förrän nästa räkenskapsår är upplagt. {kontantmetod_cutoff_suspended_message_sv()}"
                if suspended
                else "Kontantmetodens bokslutsavgränsning kan inte bokföras förrän nästa räkenskapsår är upplagt. Skapa nästa period, förhandsgranska och bokför avgränsningen innan bokslut."
              ),
            }
          )
        else:
          assessment = await assess_kontantmetod_cutoff(
            session, company_id, period, next_period["id"], await resolve_company_entity_type(session, company_id, settings["entity_type"])
          )
          collection = assessment.collection
          invalid_count = len(collection.unknown_vat_treatment) + len(collection.stray_vat_on_zero_rate)
          outstanding_count = len(collection.receivables) + len(collection.payables)

          # A warning, never a blocker: the assumption is the reskontra's own as-of rule.
          undated_note = undated_settlements_note(len(collection.undated_settlements), period["period_end"])
          if undated_note:
            warnings.append(undated_note)

          if invalid_count > 0:
            blockers.append(
              {
                "code": "KONTANTMETOD_CUTOFF_REQUIRED",
                "message": (
                  f"{invalid_count} fakturor kan inte tas med i kontantmetodens bokslutsavgränsning på grund av saknad eller oförenlig momsinställning. Rätta fakturorna. {kontantmetod_cutoff_suspended_message_sv()}"
                  if suspended
                  else f"{invalid_count} fakturor kan inte tas med i kontantmetodens bokslutsavgränsning på grund av saknad eller oförenlig momsinställning. Rätta fakturorna och bokför avgränsningen innan bokslut."
                ),
              }
            )
          elif not assessment.postings.complete:
            if outstanding_count > 0:
              message = (
                f"{outstanding_count} obetalda fakturor var utestående vid periodens slut och ska tas med i kontantmetodens bokslutsavgränsning (BFL 5 kap 2 §). {kontantmetod_cutoff_suspended_message_sv()}"
                if suspended
                else f"{outstanding_count} obetalda fakturor var utestående vid periodens slut. Förhandsgranska och bokför kontantmetodens bokslutsavgränsning med vändningar innan bokslut (BFL 5 kap 2 §)."
              )
            else:
              message = "En tidigare kontantmetodavgränsning stämmer inte längre med reskontran. Kontrollera och rätta verifikaten innan bokslut."
            blockers.append({"code": "KONTANTMETOD_CUTOFF_REQUIRED", "message": message})
    except Exception as err:
      _reraise_stub(err)
      log.warning("kontantmetoden cut-off readiness check failed", error=str(err))
      blockers.append(
        {
          "code": "KONTANTMETOD_CUTOFF_CHECK_FAILED",
          "message": "Kontrollen av kontantmetodens bokslutsavgränsning kunde inte genomföras: försök igen innan bokslut",
        }
      )

  # Unbooked bank transactions in the period: lockPeriod refuses at step 7, after the closing entry posted at step 4.
  # Same counter as the lock guard; fails CLOSED.
  unbooked_transaction_count = 0
  try:
    unbooked = await count_unbooked_in_period(session, company_id, period["period_start"], period["period_end"])
    unbooked_transaction_count = unbooked.untriaged + unbooked.business_unbooked
    if unbooked_transaction_count > 0:
      blockers.append(
        {
          "code": "UNBOOKED_TRANSACTIONS",
          "message": f"{unbooked_transaction_count} transaktioner i perioden saknar bokföring: bokför dem eller markera dem som privata innan bokslut",
        }
      )
  except Exception as err:
    _reraise_stub(err)
    log.warning("unbooked-transaction readiness check failed", error=str(err))
    blockers.append({"code": "UNBOOKED_CHECK_FAILED", "message": "Kontrollen av obokförda transaktioner kunde inte genomföras: försök igen"})

  return {
    "ready": len(blockers) == 0,
    "blockers": blockers,
    "errors": [b["message"] for b in blockers],
    "warnings": warnings,
    "draftCount": drafts,
    "voucherGaps": voucher_gaps,
    "unexplainedGaps": unexplained_gaps,
    "sequenceMismatches": sequence_mismatches,
    "trialBalanceBalanced": trial_balance_balanced,
    "unbookedTransactionCount": unbooked_transaction_count,
  }


# ── previewYearEndClosing ──────────────────────────────────────────────────────────────────────────────────────────


async def preview_year_end_closing(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, fiscal_period_id: str, *, result_appropriation: bool = True
) -> dict[str, Any]:
  """YearEndPreview {netResult, closingAccount, closingAccountName, closingLines, resultAccountSummary,
  currencyRevaluation, bolagsskattMissing, resultAppropriation}: the closing entry the close would book, without
  persisting anything, plus the omföring it books in the next period unless `result_appropriation` is False."""
  company = str(company_id)
  settings = await _one(session, "SELECT entity_type FROM company_settings WHERE company_id = :c", {"c": company})
  entity_type = await resolve_company_entity_type(session, company_id, settings["entity_type"] if settings else None)
  accounts = result_closing_accounts(entity_type)
  closing_account, closing_account_name = str(accounts["closing"]), str(accounts["closingName"])

  # The trial balance's individual balances in class 3-8.
  rows = (await reports.generate_trial_balance(session, company_id, fiscal_period_id, closing_entry="include"))["rows"]
  result_rows = [r for r in rows if 3 <= _num(r["account_class"]) <= 8]

  # Zero each result account.
  closing_lines: list[dict[str, Any]] = []
  summary: list[dict[str, Any]] = []
  for account in result_rows:
    net_balance = _num(account["closing_debit"]) - _num(account["closing_credit"])
    if abs(net_balance) < ORE_TOLERANCE:
      continue
    summary.append({"account_number": account["account_number"], "account_name": account["account_name"], "amount": net_balance})
    if net_balance > 0:
      closing_lines.append(
        {
          "account_number": account["account_number"],
          "debit_amount": 0,
          "credit_amount": round_ore_double(net_balance),
          "line_description": f"Closing: {account['account_name']}",
        }
      )
    else:
      closing_lines.append(
        {
          "account_number": account["account_number"],
          "debit_amount": round_ore_double(abs(net_balance)),
          "credit_amount": 0,
          "line_description": f"Closing: {account['account_name']}",
        }
      )

  # The final line transfers the net result to the closing account (2099/2010): profit credit, loss debit.
  total_closing_debit = 0.0
  total_closing_credit = 0.0
  for line in closing_lines:
    total_closing_debit += line["debit_amount"]
  for line in closing_lines:
    total_closing_credit += line["credit_amount"]
  # By construction the signed amount transferred to the closing account (issue #766).
  net_result = round_ore_double(total_closing_debit - total_closing_credit)
  balancing_amount = round_ore_double(abs(total_closing_debit - total_closing_credit))
  if balancing_amount > ORE_TOLERANCE:
    description = f"Årets resultat → {closing_account_name}"
    if total_closing_debit > total_closing_credit:
      closing_lines.append({"account_number": closing_account, "debit_amount": 0, "credit_amount": balancing_amount, "line_description": description})
    else:
      closing_lines.append({"account_number": closing_account, "debit_amount": balancing_amount, "credit_amount": 0, "line_description": description})

  period_data = await _one(
    session, "SELECT period_end FROM fiscal_periods WHERE id = CAST(:p AS text)::uuid AND company_id = :c", {"p": str(fiscal_period_id), "c": company}
  )

  currency_revaluation = None
  if period_data is not None:
    reval_preview = await revaluation.preview_currency_revaluation(session, company_id, period_data["period_end"])
    if len(reval_preview["items"]) > 0:
      currency_revaluation = reval_preview

  # Advisory: an AB closing a profit year normally booked bolagsskatt (89xx, 8999 excluded).
  has_tax_account = any(a["account_number"].startswith("89") and a["account_number"] != "8999" for a in summary)
  bolagsskatt_missing = closing_account == "2099" and net_result > ORE_TOLERANCE and not has_tax_account

  # The omföring the close books in the next period (feedback seq 707985).
  appropriation = None
  if period_data is not None and result_appropriation is not False:
    net_effect = _num(currency_revaluation["netEffect"]) if currency_revaluation is not None else 0
    appropriation = await preview_result_appropriation(
      session,
      company_id,
      period_id=str(fiscal_period_id),
      period_end=period_data["period_end"],
      entity_type=entity_type,
      projected_ib_net=round_ore_double(result_account_leftover(rows, closing_account) + net_result + net_effect),
    )

  return {
    "netResult": net_result,
    "closingAccount": closing_account,
    "closingAccountName": closing_account_name,
    "closingLines": closing_lines,
    "resultAccountSummary": summary,
    "currencyRevaluation": currency_revaluation,
    "bolagsskattMissing": bolagsskatt_missing,
    "resultAppropriation": appropriation,
  }


# ── executeYearEndClosing ──────────────────────────────────────────────────────────────────────────────────────────


async def execute_year_end_closing(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, fiscal_period_id: str) -> dict[str, Any]:
  """YearEndResult: 1 validate readiness, 2 currency revaluation, 3 the closing preview with its öre-balance check,
  4 the closing entry (zeros class 3-8), 5 closing_entry_id on the period, 6 the next period (reused or created),
  7 lock, 8 close (irreversible), 9 opening balances in the next period, 10 the IB/UB continuity check, 11 the
  omföring of the prior result (non-fatal)."""
  company = str(company_id)

  # 1. Validate readiness.
  validation = await validate_year_end_readiness(session, company_id, user_id, fiscal_period_id)
  if not validation["ready"]:
    raise YearEndError(f"Bokslutet kan inte verkställas: {'; '.join(validation['errors'])}")

  period = await fetch_period(session, company_id, fiscal_period_id)
  if period is None:
    raise YearEndError("Fiscal period not found")
  period_id = period["id"]

  # 2. The currency revaluation BEFORE the closing entry (it posts to 3960/7960, which the close then zeros).
  revaluation_result = await revaluation.execute_currency_revaluation(session, company_id, period["period_end"], period_id, user_id)

  # 3. The closing preview (revaluation included), without the omföring disclosure.
  preview = await preview_year_end_closing(session, company_id, user_id, period_id, result_appropriation=False)
  if len(preview["closingLines"]) == 0:
    raise YearEndError("No result accounts to close: period has no activity")

  # 3a. INVARIANT: the closing entry balances to the öre before commit.
  pre_debit = 0.0
  pre_credit = 0.0
  for line in preview["closingLines"]:
    pre_debit += line["debit_amount"]
  for line in preview["closingLines"]:
    pre_credit += line["credit_amount"]
  pre_commit_debit = round_ore_double(pre_debit)
  pre_commit_credit = round_ore_double(pre_credit)
  if abs(pre_commit_debit - pre_commit_credit) > ORE_TOLERANCE:
    raise YearEndError(f"Bokslutsverifikationen balanserar inte: debet={js_number(pre_commit_debit)}, kredit={js_number(pre_commit_credit)}")

  # 4. The closing entry via the journal engine.
  closing_entry = await engine.create_journal_entry(
    session,
    company_id,
    user_id,
    {
      "fiscal_period_id": period_id,
      "entry_date": period["period_end"],
      "description": f"Årsbokslut {period['name']}",
      "source_type": "year_end",
      "voucher_series": "A",
      "lines": preview["closingLines"],
    },
  )

  # 4a. INVARIANT: class 3-8 nets to exactly 0 after the closing entry; otherwise reverse it and fail loud.
  try:
    post_close = await reports.generate_trial_balance(session, company_id, period_id, closing_entry="include")
    result_net = 0.0
    for row in post_close["rows"]:
      if 3 <= _num(row["account_class"]) <= 8:
        result_net += _num(row["closing_debit"]) - _num(row["closing_credit"])
    result_net = round_ore_double(result_net)
    if abs(result_net) > ORE_TOLERANCE:
      raise YearEndError(f"Resultatkonton (klass 3-8) saknar nollställning efter bokslut: nettot är {js_number(result_net)} SEK")
  except Exception:
    await _safe_reverse(session, company_id, user_id, closing_entry["id"], "closing entry")
    raise

  # 5. closing_entry_id on the period.
  try:
    async with session.begin_nested():
      await session.execute(
        text("UPDATE fiscal_periods SET closing_entry_id = CAST(:e AS text)::uuid WHERE id = CAST(:p AS text)::uuid AND company_id = :c"),
        {"e": closing_entry["id"], "p": period_id, "c": company},
      )
  except DBAPIError as e:
    raise YearEndError(f"Failed to set closing_entry_id: {pg_error_message(e)}") from e

  # 6. The next period, BEFORE locking/closing this one (a stable English error, no DB-sourced data).
  existing_next = await find_next_period(session, company_id, period_id)
  if existing_next is not None:
    if existing_next["opening_balance_entry_id"]:
      raise YearEndError("Next fiscal period already has opening balance entry posted; reverse it before re-running year-end")
    next_period = existing_next
  else:
    next_period = await create_next_period(session, company_id, user_id, period_id)

  # 7. Lock, 8. close: irreversible per BFL; every guard that can fail on prior state ran before this point.
  await lock_period(session, company_id, user_id, period_id)
  await close_period(session, company_id, user_id, period_id)

  # 9. Opening balances in the next period.
  opening_balance_entry = await generate_opening_balances(session, company_id, user_id, period_id, next_period["id"])

  # 10. IB/UB continuity, persisted; any account off by more than ORE_TOLERANCE reverses both entries (best effort).
  continuity = await reports.validate_balance_continuity(session, company_id, next_period["id"])
  try:
    async with session.begin_nested():
      await session.execute(
        text("UPDATE fiscal_periods SET continuity_verified = :v WHERE id = CAST(:p AS text)::uuid AND company_id = :c"),
        {"v": bool(continuity["valid"]), "p": next_period["id"], "c": company},
      )
  except DBAPIError:
    pass  # the TS left this update's error unread
  over_tolerance = [d for d in continuity["discrepancies"] if abs(_num(d["difference"])) > ORE_TOLERANCE]
  if over_tolerance:
    await _safe_reverse(session, company_id, user_id, opening_balance_entry["id"], "opening balance entry")
    await _safe_reverse(session, company_id, user_id, closing_entry["id"], "closing entry")
    details = "; ".join(
      f"{d['account_number']}: UB={_js(d['previous_ub_net'])}, IB={_js(d['current_ib_net'])}, diff={_js(d['difference'])}" for d in over_tolerance
    )
    raise YearEndError(f"IB/UB-kontinuitet misslyckades: {len(over_tolerance)} konto(n) avviker. {details}")

  # 11. Omföra föregående års resultat in the new period (a separate verifikat; non-fatal).
  result_appropriation_entry = None
  result_appropriation_failed = False
  try:
    result_appropriation_entry = await generate_result_appropriation(session, company_id, user_id, next_period["id"])
  except Exception as err:
    _reraise_stub(err)
    result_appropriation_failed = True
    log.error(
      "year-end: result appropriation omföring failed (non-fatal)",
      error=str(err),
      operation="year_end.result_appropriation",
      alert=True,
      companyId=company,
      entityType="fiscal_period",
      entityId=next_period["id"],
    )

  closed_period = await fetch_period(session, company_id, period_id)
  if closed_period is not None:
    await event_bus.emit(event(PeriodYearClosed(period=closed_period, company_id=company, user_id=str(user_id))), session=session)

  return {
    "closingEntry": closing_entry,
    "nextPeriod": next_period,
    "openingBalanceEntry": opening_balance_entry,
    "revaluationEntry": revaluation_result.get("entry") if revaluation_result else None,
    "resultAppropriationEntry": result_appropriation_entry,
    "resultAppropriationFailed": result_appropriation_failed,
    "continuity": continuity,
  }


# ── generateOpeningBalances ────────────────────────────────────────────────────────────────────────────────────────


async def generate_opening_balances(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, closed_period_id: str, next_period_id: str
) -> dict[str, Any]:
  """The next period's opening balance entry from the closed period's balance-sheet accounts (class 1-2), each split
  per project (issue #3313) with the VAT accounts unsplit; the entry must balance."""
  company = str(company_id)
  next_period = await fetch_period(session, company_id, next_period_id)
  if next_period is None:
    raise YearEndError("Next fiscal period not found")

  rows = (await reports.generate_trial_balance(session, company_id, closed_period_id, closing_entry="include"))["rows"]
  balance_sheet_accounts = [r for r in rows if 1 <= _num(r["account_class"]) <= 2]

  # The project split runs after the period was closed: a failure falls back to one line per account (alerted).
  object_balances: dict[str, list[dict[str, Any]]] = {}
  try:
    object_balances = await fetch_object_closing_balances(session, company_id, closed_period_id)
  except Exception as err:
    _reraise_stub(err)
    log.error(
      "year-end: opening balance project split failed, IB booked per account (non-fatal)",
      error=str(err),
      operation="year_end.opening_balance_split",
      alert=True,
      companyId=company,
      entityType="fiscal_period",
      entityId=str(next_period_id),
    )

  account_totals = [
    {"account_number": a["account_number"], "account_name": a["account_name"], "net": _num(a["closing_debit"]) - _num(a["closing_credit"])}
    for a in balance_sheet_accounts
  ]
  opening_lines = build_opening_balance_lines(account_totals, object_balances)
  if not opening_lines:
    raise YearEndError("No balance sheet accounts with non-zero closing balance")

  total_debit = 0.0
  total_credit = 0.0
  for line in opening_lines:
    total_debit += _num(line["debit_amount"])
  for line in opening_lines:
    total_credit += _num(line["credit_amount"])
  if abs(total_debit - total_credit) > ORE_TOLERANCE:
    raise YearEndError(
      f"Ingående balanser balanserar inte: debet={js_number(round_ore_double(total_debit))}, kredit={js_number(round_ore_double(total_credit))}"
    )

  def entry_input(lines: list[dict[str, Any]]) -> dict[str, Any]:
    return {
      "fiscal_period_id": next_period_id,
      "entry_date": next_period["period_start"],
      "description": f"Ingående balans {next_period['name']}",
      "source_type": "opening_balance",
      "voucher_series": "A",
      "lines": lines,
    }

  # The project bags are copied from posted history, so the registry must not refuse them (replay_dimensions).
  try:
    opening_entry = await engine.create_journal_entry(session, company_id, user_id, entry_input(opening_lines), replay_dimensions=True)
  except Exception as err:
    # Retry per account only when nothing can have been posted: the draft never reached commit, or the commit was
    # refused with a Postgres code (its transaction rolled back), and a re-read finds no posted IB.
    refused_before_posting = isinstance(err, BookkeepingDatabaseError) and (
      err.operation == "create_entry_lines" or (err.operation == "commit_entry" and err.pgCode is not UNDEFINED and bool(err.pgCode))
    )
    had_split = any(line.get("dimensions") is not None for line in opening_lines)
    if not had_split or not refused_before_posting:
      raise
    if await _may_have_posted_opening_balance(session, company_id, next_period_id):
      raise
    log.error(
      "year-end: opening balance with project split refused, IB booked per account (non-fatal)",
      error=str(err),
      operation="year_end.opening_balance_split",
      alert=True,
      companyId=company,
      entityType="fiscal_period",
      entityId=str(next_period_id),
    )
    opening_entry = await engine.create_journal_entry(session, company_id, user_id, entry_input(build_opening_balance_lines(account_totals, {})))

  try:
    async with session.begin_nested():
      await session.execute(
        text("""
          UPDATE fiscal_periods SET opening_balance_entry_id = CAST(:e AS text)::uuid, opening_balances_set = true
           WHERE id = CAST(:p AS text)::uuid AND company_id = :c
        """),
        {"e": opening_entry["id"], "p": str(next_period_id), "c": company},
      )
  except DBAPIError as e:
    raise YearEndError(f"Failed to set opening_balance_entry_id: {pg_error_message(e)}") from e

  return opening_entry


async def _may_have_posted_opening_balance(session: AsyncSession, company_id: UUID | str, fiscal_period_id: str) -> bool:
  """True unless a read confirms the period holds no posted opening balance entry (a failed read counts as "may")."""
  rows = await _all(
    session,
    """
      SELECT id FROM journal_entries
       WHERE company_id = :c AND fiscal_period_id = CAST(:p AS text)::uuid AND source_type = 'opening_balance' AND status = 'posted'
       LIMIT 1
    """,
    {"c": str(company_id), "p": str(fiscal_period_id)},
  )
  if rows is None:
    return True
  return len(rows) > 0


def _has_usable_fx_rate(rate: Any) -> bool:
  """A stored rate is usable only when present and strictly positive."""
  return rate is not None and _num(rate) > 0


def _num_or_zero(value: Any) -> float:
  """`Number(x) || 0`."""
  n = _num(value)
  return 0.0 if math.isnan(n) else n


async def _count_open_fx_items_at_balansdagen(session: AsyncSession, company_id: UUID | str, balansdagen: str) -> dict[str, int]:
  """{revaluable, unconverted}: the foreign-currency receivables and payables still open on balansdagen, measured AS
  OF balansdagen (a historical balansdagen widens the population to invoices dated on or before it and walks the
  outstanding back through the payment history). Not gated by fxExposureScope: an unbooked FX row is exactly the case
  worth warning about."""
  is_historical = balansdagen < reports.today_iso_date()
  columns = "id, status, currency, exchange_rate, total, paid_amount, remaining_amount, paid_at"
  params: dict[str, Any] = {"c": str(company_id), "d": balansdagen}

  receivable_scope = (
    "status IN ('sent', 'overdue', 'partially_paid', 'paid') AND invoice_date <= CAST(:d AS text)::date"
    if is_historical
    else "status IN ('sent', 'overdue', 'partially_paid')"
  )
  receivables = await _rows_or_raise(
    session,
    f"SELECT {columns} FROM invoices WHERE company_id = :c AND document_type = 'invoice' AND currency <> 'SEK' AND {receivable_scope} ORDER BY id",
    params,
  )
  payable_scope = (
    "status IN ('registered', 'approved', 'overdue', 'partially_paid', 'paid') AND invoice_date <= CAST(:d AS text)::date"
    if is_historical
    else "status IN ('registered', 'approved', 'overdue', 'partially_paid')"
  )
  payables = await _rows_or_raise(
    session, f"SELECT {columns} FROM supplier_invoices WHERE company_id = :c AND currency <> 'SEK' AND {payable_scope} ORDER BY id", params
  )

  receivable_payments = (
    await reports.fetch_payments_as_of(session, "invoice_payments", "invoice_id", company_id, balansdagen) if is_historical and receivables else None
  )
  payable_payments = (
    await reports.fetch_payments_as_of(session, "supplier_invoice_payments", "supplier_invoice_id", company_id, balansdagen)
    if is_historical and payables
    else None
  )

  counts = {"revaluable": 0, "unconverted": 0}

  def tally(rows: list[dict[str, Any]], payments: dict[str, Any] | None, live_outstanding: Any) -> None:
    for row in rows:
      total = _num_or_zero(row["total"])
      live = live_outstanding(row)
      outstanding = _num(reports.outstanding_as_of(row, total, live, payments, balansdagen)) if payments is not None else live
      # Settled on or before balansdagen: nothing was open to value.
      if outstanding <= 0:
        continue
      if _has_usable_fx_rate(row["exchange_rate"]):
        counts["revaluable"] += 1
      else:
        counts["unconverted"] += 1

  # Each side uses its own reskontra's definition of outstanding.
  tally(receivables, receivable_payments, lambda r: round_ore_double(_num_or_zero(r["total"]) - _num_or_zero(r["paid_amount"])))
  tally(payables, payable_payments, lambda r: _num_or_zero(r["remaining_amount"]))
  return counts


async def _rows_or_raise(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  """fetchAllRows: every row, raising on a database error (one SELECT has no PostgREST page cap)."""
  async with session.begin_nested():
    return [pg_row(r) for r in (await session.execute(text(sql), params)).mappings().all()]


async def _safe_reverse(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, entry_id: str, label: str) -> None:
  """Best-effort storno for the rollback paths: a failure is logged and swallowed so the caller re-raises the
  original invariant error."""
  try:
    await engine.reverse_entry(session, company_id, user_id, entry_id)
  except Exception as err:
    _reraise_stub(err)
    log.error(
      f"year-end rollback: could not reverse {label}",
      error=str(err),
      operation="year_end.rollback",
      companyId=str(company_id),
      entityType="journal_entry",
      entityId=entry_id,
    )
