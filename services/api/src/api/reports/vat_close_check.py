"""The momsdeklaration's filing verdict and the "can I close VAT?" answer (port of src/lib/reports/vat-close-check.ts), computed once for
every door: gnubok_vat_close_check, the v1 compliance check (type=vat_close), and every path that sends a declaration to Skatteverket.
The report it judges is api.reports.vat_report."""

from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal, TypedDict, cast
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.verifikat_without_documents import verifikat_without_documents
from api.common.composition.missing_underlag_errands import MISSING_UNDERLAG_ERRANDS
from api.common.dates import today_iso_stockholm
from api.common.format import format_currency, intl_decimal
from api.common.js_error import error_message
from api.common.logger import create_logger
from api.common.refusal import coded_refusal
from api.common.shared_types import KontantmetodCutoffVatFacts
from api.common.swedish_months import swedish_month_name
from api.companies.entity_type import fiscal_year_locked_to_calendar, is_entity_type
from api.money import round_ore, sum_ore, to_double
from api.reconciliation import bank_reconciliation
from api.reconciliation.cash_account_scope import DEFAULT_SETTLEMENT_ACCOUNT, CashAccountScope, resolve_cash_account_scope
from api.reports import periodisk_sammanstallning, rc_basis_gaps
from api.reports import vat_close_hints as hints
from api.reports.eu_trade import eu_trade_in_rutor, format_eu_trade_boxes, helarsmoms_has_eu_trade
from api.reports.repository import VatCloseCheckRepository
from api.reports.vat_declaration import rc_input_totals_from_declaration
from api.reports.vat_declaration_checks import run_vat_declaration_checks, self_assessed_vat_without_any_input_vat
from api.reports.vat_filing_gate import RcBasisGapScan, is_filing_blocked, with_rc_basis_gap_findings
from api.reports.vat_manual_filing import build_filed_amounts
from api.reports.vat_period_comparison import compare_vat_periods
from api.reports.vat_report import EXCLUDED_SETTLEMENT_ENTRIES_CAP, VatExcludedSettlementEntry, VatReport, compute_vat_report_with_rutor
from api.reports.vat_settlement_account_drift import SettlementAccountAging, SettlementAccountDrift, compute_settlement_account_drift
from api.tax.deadline_config import get_vat_deadline_for_period
from api.tax.swedish_holidays import adjust_deadline_to_next_banking_day
from api.transactions.unbooked import count_unbooked_bank_transactions
from api.vat import check_review_store, kontantmetod_cutoff_vat_facts
from api.vat.check_reviews import VatCheckReviewInputs, apply_vat_check_reviews, is_reviewable_vat_check

log = create_logger("reports/vat-close-check")


class VatFilingVerdict(TypedDict):
  """The declaration's findings, whether an ERROR among them blocks the filing (the state the UI disables Skicka on), and the
  per-verifikat basis gaps they were folded with, None when that scan failed."""

  checks: Sequence[Mapping[str, Any]]
  blocked: bool
  gaps: list[dict[str, Any]] | None


async def vat_filing_verdict(
  session: AsyncSession,
  company_id: UUID | str,
  declaration: Mapping[str, Any],
  *,
  fiscal_period_id: UUID | str | None = None,
  kontantmetod_cutoff: KontantmetodCutoffVatFacts | None = None,
) -> VatFilingVerdict:
  """vatFilingVerdict: the "Kontroll av underlaget" gate the web computes in the browser, composed the same way on the server. Every
  path that sends a declaration to Skatteverket runs it first and refuses when `blocked`; the manual eSKD/PDF filing stays ungated.

  A failed per-verifikat scan becomes an explicit WARNING, since an empty list reads as "no problems". `fiscal_period_id` scans the
  räkenskapsår the declaration was computed for: pass what the declaration got. `kontantmetod_cutoff` feeds the year-end cut-off
  WARNINGs (#3440); the filing paths do not pay for that read, since a WARNING never changes `blocked`."""
  period = declaration["period"]
  gaps: list[dict[str, Any]] | None = None
  scan: RcBasisGapScan = {"status": "unavailable"}
  try:
    async with session.begin_nested():
      gaps = await rc_basis_gaps.find_rc_basis_gaps(
        session, company_id, period["type"], period["year"], period["period"], fiscal_period_id=str(fiscal_period_id) if fiscal_period_id else None
      )
    scan = {"status": "scanned", "gapCount": len(gaps)}
  except Exception as err:
    log.warn("reverse-charge basis scan unavailable", {"companyId": str(company_id), "error": error_message(err)})
  checks = with_rc_basis_gap_findings(
    run_vat_declaration_checks(
      declaration["rutor"],
      rc_input_totals_from_declaration(declaration),
      {
        "revenueAccountsWithoutRuta": declaration.get("revenueAccountsWithoutRuta") or (),
        "vatAccountsWithoutRuta": declaration.get("vatAccountsWithoutRuta") or (),
        "kontantmetodCutoff": kontantmetod_cutoff if kontantmetod_cutoff is not None else declaration.get("kontantmetodCutoff"),
      },
    ),
    scan,
    {"rutor": declaration["rutor"], "rcBasisByRate": declaration["rcBasisByRate"]} if declaration.get("rcBasisByRate") else None,
  )
  return {"checks": checks, "blocked": is_filing_blocked(checks), "gaps": gaps}


async def vat_filing_verdict_with_reviews(
  session: AsyncSession, company_id: UUID | str, declaration: Mapping[str, Any], *, fiscal_period_id: UUID | str | None = None
) -> tuple[VatFilingVerdict, VatCheckReviewInputs]:
  """vatFilingVerdictWithReviews: the verdict with the period's stored reviews applied (crm#1171), for the readers that report findings
  to someone, and the inputs the reviews were judged on. `blocked` is the same either way, because a review never attaches to an
  ERROR. A failed review read leaves the warnings unreviewed: they nag once more, nothing is hidden."""
  period = declaration["period"]
  cutoff = await kontantmetod_cutoff_vat_facts.fetch_kontantmetod_cutoff_vat_facts(session, company_id, period["start"], period["end"])
  verdict = await vat_filing_verdict(session, company_id, declaration, fiscal_period_id=fiscal_period_id, kontantmetod_cutoff=cutoff)
  inputs: VatCheckReviewInputs = {"declaration": declaration, "gaps": verdict["gaps"]}
  if not any(is_reviewable_vat_check(check, inputs) for check in verdict["checks"]):
    return verdict, inputs
  try:
    async with session.begin_nested():
      reviews = await check_review_store.list_vat_check_reviews(session, company_id, period, with_labels=True)
  except Exception as err:
    log.warn("vat check reviews unavailable, reporting warnings unreviewed", {"error": error_message(err)})
    reviews = []
  return {**verdict, "checks": apply_vat_check_reviews(verdict["checks"], reviews, inputs)}, inputs


def to_completeness_findings(checks: Iterable[Mapping[str, Any]], inputs: VatCheckReviewInputs | None = None) -> list[dict[str, Any]]:
  """toCompletenessFindings: findings for a machine surface, with the stable `code` an agent branches on. With `inputs` (the readers
  that apply reviews) each finding also says whether it can be marked reviewed and who did."""
  return [
    {
      "code": check["code"],
      "status": check["status"],
      "message": check["message"],
      "rutor": list(check.get("rutor") or []),
      **({"reviewable": is_reviewable_vat_check(check, inputs), "review": check.get("review")} if inputs is not None else {}),
    }
    for check in checks
  ]


# ── The close check ─────────────────────────────────────────────────────

type Severity = Literal["high", "medium", "low"]
type Blocker = dict[str, Any]
"""`{kind, severity, count, message, hint}` and, per kind: `entries` (momsredovisning_entries_excluded), `eu_sales`
(unattributed_eu_sale), `as_of` and `settlement_accounts` (earlier_vat_on_settlement_account), each list capped at
EXCLUDED_SETTLEMENT_ENTRIES_CAP; `check_code` when it comes from the shared declaration checks."""

_DRIFT_SOURCES_IN_MESSAGE = 5
_MIN_DRIFT_KR = 100
_MISSING_UNDERLAG_MIN_GROSS_SEK = 4000
"""ML 17 kap. 26-28 §§ (förenklad faktura) states 4 000 kr inclusive of moms, so it is held against gross_amount."""
_MISSING_UNDERLAG_PAGE = 100

_RC_COMPLETENESS_CODES = frozenset({"RC_BASIS_MISSING", "RC_OUTPUT_MISSING", "RC_INPUT_VAT_MISMATCH"})
"""The findings on the omvänd-skattskyldighet pair keep the blocker kind clients already switch on."""


def agent_amount(amount: Any) -> str:
  """AGENT_AMOUNT_FORMAT: plain two-decimal amounts for agent-facing prose ("1234.50")."""
  shown = intl_decimal(amount, locale="en-US", minimum_fraction_digits=2, maximum_fraction_digits=2)
  return shown.replace(",", "")


def _blocker(kind: str, severity: Severity, count: int, message: str, hint: str, **extra: Any) -> Blocker:
  return {"kind": kind, "severity": severity, "count": count, "message": message, "hint": hint, **extra}


def _drift_sources_text(account: SettlementAccountAging) -> str:
  """ " (från A-12 2026-03-31: 30 000 kr, ...)": the verifikat one account's drift comes from, empty when none is known."""
  named = []
  for entry in account["entries"][:_DRIFT_SOURCES_IN_MESSAGE]:
    counted = format_currency(entry["counted"], "SEK")
    share = f"{counted} av {format_currency(entry['amount'], 'SEK')}" if entry["counted"] < entry["amount"] else counted
    named.append(f"{'ingående balans ' if entry['opening_balance'] else ''}{entry['voucher_label']} {entry['entry_date']}: {share}")
  if (more := len(account["entries"]) - _DRIFT_SOURCES_IN_MESSAGE) > 0:
    named.append(f"{more} verifikat till")
  if account["unattributed"] > 0:
    named.append(f"{format_currency(account['unattributed'], 'SEK')} som inget verifikat på kontot förklarar")
  return f" (från {', '.join(named)})" if named else ""


def settlement_account_drift_blocker(drift: SettlementAccountDrift) -> Blocker | None:
  """settlementAccountDriftBlocker: the medium finding for moms left on 2650/1650 after Skatteverket charged or paid it. Never a stop:
  the period declared is right, the books around it are not. Below 100 kr it is rounding. It states the day, the balance the amount is
  part of and the verifikat it comes from, so it can be laid beside the huvudbok (crm#1924)."""
  payable, receivable = drift["payable"], drift["receivable"]
  flagged = [account for account in (payable, receivable) if account["drift"] >= _MIN_DRIFT_KR]
  if not flagged:
    return None
  parts = []
  for account in flagged:
    amount = f"{format_currency(account['drift'], 'SEK')} av saldot {format_currency(account['balance'], 'SEK')}"
    parts.append(
      f"{amount} på 2650 är moms att betala som fördes dit före {account['window_start']} och som Skatteverkets debitering aldrig har "
      + f"bokförts mot{_drift_sources_text(account)}"
      if account is payable
      else f"{amount} på 1650 är moms att få tillbaka som fördes dit före {account['window_start']} och som aldrig har bokförts som "
      + f"utbetald{_drift_sources_text(account)}"
    )
  return _blocker(
    "earlier_vat_on_settlement_account",
    "medium",
    len(parts),
    f"Läget i bokföringen per {drift['as_of']}, oavsett vilken period kontrollen gäller: {'; '.join(parts)}. Tidigare perioders moms "
    + "ligger alltså kvar, och skulden eller fordran i balansräkningen stämmer inte.",
    hints.SETTLEMENT_ACCOUNT_DRIFT_HINT,
    as_of=drift["as_of"],
    settlement_accounts=[
      {**account, "entries": account["entries"][:EXCLUDED_SETTLEMENT_ENTRIES_CAP], "entry_count": len(account["entries"])} for account in flagged
    ],
  )


def _unattributed_eu_sale_blockers(sales: Sequence[Mapping[str, Any]] | None) -> list[Blocker]:
  """unattributedEuSaleBlockers: the periodisk sammanställning's UNATTRIBUTED_EU_SALE findings, one blocker per severity, with its own
  rule: an EU goods or trepartshandel sale (ruta 35/38) without a buyer blocks, a service (ruta 39) warns. None is a read that failed:
  said, since an empty list would read as "every EU sale has a buyer"."""
  if sales is None:
    return [
      _blocker(
        "unattributed_eu_sale",
        "medium",
        0,
        "Periodisk sammanställning kunde inte stämmas av mot rutorna 35, 38 och 39: det går inte att säga om "
        + "varje EU-försäljning i perioden har en köpare med VAT-nummer.",
        "Kör gnubok_get_periodisk_sammanstallning för perioden före inlämning.",
      )
    ]
  blockers = []
  for level in ("error", "warning"):
    group = [sale for sale in sales if sale["level"] == level]
    if not group:
      continue
    goods = level == "error"
    what = (
      f"{len(group)} verifikat bokför EU-försäljning {'av varor eller trepartshandel (ruta 35/38)' if goods else 'av tjänster (ruta 39)'} "
      + f"på sammanlagt {format_currency(sum_ore(sale.get('amount') or 0 for sale in group))} utan någon kundfaktura som anger köparens VAT-nummer"
    )
    together = (
      f"{what}. En EU-varuförsäljning ska alltid redovisas per köpare, så periodisk sammanställning kan inte lämnas förrän köparna finns med."
      if goods
      else f"{what}, så periodisk sammanställning kan vara ofullständig. Om köparen har ett VAT-nummer och tjänsten beskattas i köparens "
      + "land ska köparen redovisas."
    )
    blockers.append(
      _blocker(
        "unattributed_eu_sale",
        "high" if goods else "medium",
        len(group),
        group[0]["message"] if len(group) == 1 else together,
        hints.UNATTRIBUTED_EU_SALE_HINT,
        eu_sales=[
          {"journal_entry_id": sale.get("journalEntryId"), "amount": sale.get("amount"), "message": sale["message"]}
          for sale in group[:EXCLUDED_SETTLEMENT_ENTRIES_CAP]
        ],
      )
    )
  return blockers


def compute_moms_deadline(period_type: Literal["monthly", "quarterly", "yearly"], year: int, period: int, settings: Mapping[str, Any]) -> dict[str, str] | None:
  """computeMomsDeadline: the period's inlämningsdatum moved to a banking day, as `{date, label}`."""
  instance = get_vat_deadline_for_period(period_type, year, period, settings)
  if instance is None:
    return None
  day = adjust_deadline_to_next_banking_day(instance.raw_date)
  return {"date": day.isoformat(), "label": f"{day.day} {swedish_month_name(day.month)} {day.year}"}


def _deadline(report: VatReport, settings: Mapping[str, Any] | None, start_month: int | None, books_show_eu_trade: bool) -> dict[str, str] | None:
  """The deadline of the requested period, never a plausible date made of missing settings. Monthly ones need the turnover threshold,
  yearly ones the filing profile and a configured fiscal year that matches the range; quarterly ones hang on nothing. EU trade in the
  period's own rutor moves a yearly deadline earlier whatever the setting says (crm#1171, #1139)."""
  period = report.report["period"]
  period_type, year, number = period["type"], period["year"], period["period"]
  if report.not_declaration_period:
    return None
  if period_type == "quarterly":
    return compute_moms_deadline("quarterly", year, number, {"vat_taxable_base_over_40m": False})
  if settings is None:
    return None
  over_40m = settings["vat_taxable_base_over_40m"]
  if period_type == "monthly":
    return compute_moms_deadline("monthly", year, number, {"vat_taxable_base_over_40m": over_40m}) if isinstance(over_40m, bool) else None
  entity_type = settings["entity_type"]
  if not is_entity_type(entity_type):
    return None
  end_month = int(period["end"][5:7])
  first_month = 1 if end_month == 12 else end_month + 1
  calendar_year_only = fiscal_year_locked_to_calendar(entity_type)
  eu_trade = helarsmoms_has_eu_trade(settings["vat_has_eu_trade"], books_show_eu_trade)
  if not (end_month == 12 if calendar_year_only else start_month == first_month):
    return None
  if not eu_trade and not isinstance(settings["vat_has_eu_trade"], bool):
    return None
  if not calendar_year_only and not eu_trade and settings["vat_filing_method"] not in ("electronic", "paper"):
    return None
  return compute_moms_deadline(
    "yearly",
    year,
    number,
    {
      "vat_taxable_base_over_40m": over_40m is True,
      "entity_type": entity_type,
      "fiscal_year_start_month": first_month,
      "vat_has_eu_trade": eu_trade,
      "vat_filing_method": settings["vat_filing_method"],
    },
  )


class _MissingUnderlag(TypedDict):
  """`count`: verifikat that lack their underlag, less the transfers between own accounts among the rows read. `classified`: how many
  rows were read and split. `stripe`: those of `count` whose underlag is downloaded from Stripe. `own_transfer`: left out of `count`,
  since the bank statement is their underlag."""

  count: int
  classified: int
  stripe: int
  own_transfer: int


async def _missing_underlag_in_period(session: AsyncSession, company_id: UUID | str, start: str, end: str) -> _MissingUnderlag:
  """missingUnderlagInPeriod: the posted verifikat of the period that genuinely lack an underlag (BFL 5 kap. 6-7 §§) and whose gross
  reaches the floor, split by the underlag they need. verifikat_without_documents is the single owner of what lacks one; the receipt
  hunt's errands say which kind. Its total counts every one, and only the most recent max_rows are read and split. When the errands
  cannot be read, every row is counted."""
  rows: list[Mapping[str, Any]] = []
  total = 0
  for offset in range(0, MISSING_UNDERLAG_ERRANDS.max_rows, _MISSING_UNDERLAG_PAGE):
    page = await verifikat_without_documents(session, company_id, start, _MISSING_UNDERLAG_MIN_GROSS_SEK, _MISSING_UNDERLAG_PAGE, offset, end)
    if not page["ok"]:
      raise RuntimeError(f"verifikat_without_documents failed: {page.get('code') or 'unknown error'}")
    if offset == 0:
      total = page.get("total_count", 0)
    found = page.get("verifikat", [])
    rows.extend(found)
    if len(found) < _MISSING_UNDERLAG_PAGE or len(rows) >= total:
      break
  rows = rows[: MISSING_UNDERLAG_ERRANDS.max_rows]
  if not rows:
    return {"count": 0, "classified": 0, "stripe": 0, "own_transfer": 0}
  kinds: list[Any] = []
  try:
    async with session.begin_nested():
      errands = await MISSING_UNDERLAG_ERRANDS.kinds(session, company_id, rows)
    kinds = [errands.get(row["journal_entry_id"]) for row in rows]
  except Exception as err:
    log.warn("missing underlag errands unavailable: every row counted", {"companyId": str(company_id), "error": error_message(err)})
  own_transfer = kinds.count("own_transfer")
  return {"count": max(total, len(rows)) - own_transfer, "classified": len(rows), "stripe": kinds.count("stripe"), "own_transfer": own_transfer}


def _missing_underlag_blocker(missing: _MissingUnderlag, start: str, end: str) -> Blocker | None:
  count, classified, stripe, own_transfer = missing["count"], missing["classified"], missing["stripe"], missing["own_transfer"]
  if count <= 0:
    return None
  total = count + own_transfer
  message = f"{count} verifikat över {_MISSING_UNDERLAG_MIN_GROSS_SEK} kr saknar underlag"
  if stripe > 0:
    message += (
      f", varav {stripe} från Stripe: ladda ner underlaget i Stripe "
      + "(månadsfakturan för avgifterna, saldorapporten för övriga rader), det finns inte i mejlen"
    )
  if own_transfer > 0:
    message += f". {own_transfer} verifikat till räknas inte, överföringar mellan egna konton: kontoutdraget är underlaget"
  if classified < total:
    message += f". Uppdelningen gäller de {classified} senaste av {total}: bland resten kan fler vara överföringar mellan egna konton eller från Stripe"
  return _blocker(
    "missing_high_value_receipts",
    "medium",
    count,
    message,
    "BFL 5 kap 6-7 §: varje affärshändelse måste ha en verifikation med hänvisning till sitt underlag. Lista dem med "
    + f"gnubok_list_verifikat_without_documents (via gnubok_call_tool; since={start}, until={end}, min_amount={_MISSING_UNDERLAG_MIN_GROSS_SEK}): "
    + "next_step_kind säger vad varje verifikat behöver (stripe hämtas i Stripe, own_transfer räknas inte här). Para ihop via "
    + "gnubok_list_unmatched_documents.",
  )


async def get_scoped_reconciliation_status(
  session: AsyncSession, company_id: UUID | str, date_from: str | None, date_to: str | None, account_number: str | None = None
) -> tuple[dict[str, Any], CashAccountScope]:
  """getScopedReconciliationStatus: the reconciliation of one cash account and the scope it was resolved to, so no other account of the
  same currency is in the transaction total (#1295). Pass account_number only when the caller named an account: None means "the
  company's bank account", which falls back to the primary cash account."""
  scope = await resolve_cash_account_scope(session, company_id, account_number)
  if not scope.found and account_number is not None and account_number != DEFAULT_SETTLEMENT_ACCOUNT:
    raise coded_refusal(
      "CASH_ACCOUNT_NOT_FOUND",
      f"Okänt kassakonto {account_number} för det här företaget",
      {
        "description": f"No bank account of this company books to {account_number}. Pick a ledger_account from gnubok_list_cash_accounts, or "
        + 'pass account_key "bank:<cash_account_id>" instead of account_number; the skattekonto (1630) is account_key "skattekonto".',
        "tool": "gnubok_list_cash_accounts",
      },
    )
  status = await bank_reconciliation.get_reconciliation_status(
    session, company_id, date_from, date_to, scope.account_number, scope.currency, scope.cash_account_id, scope.include_unassigned
  )
  return status, scope


def _bank_blocker(status: Mapping[str, Any], account: str) -> Blocker | None:
  """What the reconciliation says of the period. Verifikat dated before the bank's history (crm#1221) are outside Stäm av's comparison,
  but this gate keeps reading them as verifikat without a bank row (crm#185): a momsperiod the bank never covered stays closed."""
  before_history = status.get("before_history_count") or 0
  if status["is_reconciled"] and before_history <= 0:
    return None
  unmatched, settled = status["unmatched_transaction_count"], status.get("settled_gl_entry_count") or 0
  without_bank_row = status["unmatched_gl_line_count"] + before_history
  difference = round_ore(to_double(status["difference"]) - to_double(status.get("before_history_total") or 0))
  unexplained = status.get("unexplained_difference")
  nothing_to_match = unmatched == 0 and unexplained is not None and abs(to_double(unexplained)) < 0.005
  # Every bank row is matched and verifikat without one explain the whole difference: the bridge calls that avstämt, yet the bank side
  # is missing for those dates.
  bank_rows_missing = nothing_to_match and without_bank_row > 0
  # The whole difference is verifikat settled against a rättelse dated outside the period (crm#1074).
  settled_elsewhere = nothing_to_match and without_bank_row == 0 and settled > 0
  if settled_elsewhere:
    message = (
      f"{settled} verifikat på {account} är kopplade mot verifikat daterade utanför perioden: periodens differens "
      + f"{agent_amount(difference)} kr är rättad i en annan period"
    )
    hint = hints.SETTLED_ELSEWHERE_HINT
  elif bank_rows_missing:
    message = f"{without_bank_row} verifikat på {account} saknar banktransaktion: banken har inga rader för de datumen"
    hint = hints.BANK_ROWS_MISSING_HINT
  else:
    # The figure compares movements only: the bank's saldo the day its history starts can differ from the books besides.
    opening, history_start = status.get("opening_difference"), status.get("history_start")
    opens_apart = bool(opening) and bool(history_start)
    message = (
      f"Bankavstämning visar differens {agent_amount(difference)} kr i rörelsen på {account}: "
      + f"bankens transaktioner{f' från {history_start}, då bankens historik börjar,' if opens_apart else ''} mot periodens verifikat "
      + f"({unmatched} omatchade banktransaktioner, {without_bank_row} omatchade huvudbokslinjer på {account})"
    )
    if opens_apart:
      message += (
        f". Bankens saldo när historiken börjar skiljer sig dessutom från bokfört saldo med {agent_amount(opening)} kr (opening_difference): "
        + "den ingående skillnaden ingår inte i differensen ovan, som bara jämför rörelser"
      )
    hint = "Granska via gnubok_get_reconciliation_status och matcha: moms beräknas från huvudboken så differenser döljer fel."
  count = unmatched + without_bank_row + (settled if settled_elsewhere else 0)
  return _blocker("bank_unreconciled", "high" if abs(difference) > 100 else "medium", count, message, hint)


def _shape_detected_blocker(excluded: Sequence[VatExcludedSettlementEntry]) -> Blocker | None:
  """The untagged verifikat the report classified as momsredovisning by shape: an inference, not a recorded intent, so they are named
  (#2805). Informational; the tagged ones the app booked itself are left out."""
  shaped = [entry for entry in excluded if entry["detected_by"] != "tagged"]
  if not shaped:
    return None
  shown = shaped[:EXCLUDED_SETTLEMENT_ENTRIES_CAP]
  named = ", ".join(f"{entry['voucher_label']} ({entry['entry_date']})" for entry in shown)
  more = f" och {len(shaped) - len(shown)} till" if len(shaped) > len(shown) else ""
  return _blocker(
    "momsredovisning_entries_excluded",
    "low",
    len(shaped),
    f"Information: {len(shaped)} verifikat utan momsredovisningstagg är klassade som momsredovisning på formen och ingår inte i rutorna: {named}{more}",
    "Blockerar inte. Formen är ett momskonto mot 2650/1650, eller enbart 26xx mot skattekontot 1630. Skiljer sig en ruta från huvudboken är "
    + "det dessa verifikat som förklarar skillnaden: granska dem med gnubok_query_journal.",
    entries=shown,
  )


_CHECK_HINTS = {
  "REVENUE_ACCOUNT_WITHOUT_RUTA": hints.REVENUE_ACCOUNT_WITHOUT_RUTA_HINT,
  "VAT_ACCOUNT_WITHOUT_RUTA": hints.VAT_ACCOUNT_WITHOUT_RUTA_HINT,
  "KONTANTMETOD_CUTOFF_INCOMPLETE": hints.KONTANTMETOD_CUTOFF_HINT,
}
_OWN_WAY_OUT = frozenset({"RC_BASIS_MISSING", "REVENUE_ACCOUNT_WITHOUT_RUTA", "VAT_ACCOUNT_WITHOUT_RUTA"})
"""The findings whose hint names its own way out: the advisory basis hint the review itself, an account without a ruta the account."""


def _check_hint(check: Mapping[str, Any], inputs: VatCheckReviewInputs, rc_output: float) -> str:
  if check.get("belowOneKrona"):
    return hints.VAT_BELOW_ONE_KRONA_HINT
  code = check["code"]
  # Only the blocking variant names the basis pair to add: told to the advisory or unread one, it would count rutor 20-24 twice.
  if code == "RC_BASIS_MISSING" and check["status"] == "ERROR":
    return hints.RC_BASIS_NEGATIVE_HINT if rc_output < 0 else hints.RC_BASIS_MISSING_HINT
  if code == "RC_BASIS_MISSING" and is_reviewable_vat_check(check, inputs):
    return hints.RC_BASIS_ADVISORY_HINT
  if code in _CHECK_HINTS:
    return _CHECK_HINTS[code]
  what = ", ".join(check.get("rutor") or []) or "underlaget"
  return f"Granska {what} i huvudboken innan inlämning (gnubok_get_general_ledger)."


def _declaration_blockers(checks: Iterable[Mapping[str, Any]], inputs: VatCheckReviewInputs) -> list[Blocker]:
  """The shared completeness findings as blockers. A WARNING a person reviewed for the period leaves them (crm#1171); an ERROR is never
  reviewed. Two warnings stop the close though not the filing: self-assessed moms with no deductible input VAT at all, which no
  partial-deduction story explains (ML 2023:200), and kontantmetoden's year-end cut-off not booked or not checkable (#88)."""
  rutor = inputs["declaration"]["rutor"]
  rc_output = sum(to_double(rutor[ruta]) for ruta in ("ruta30", "ruta31", "ruta32"))
  no_input_vat_at_all = self_assessed_vat_without_any_input_vat(rutor)
  blockers = []
  for check in checks:
    if check.get("review"):
      continue
    code = check["code"]
    escalated = check["status"] == "ERROR" or (code == "RC_INPUT_VAT_MISMATCH" and no_input_vat_at_all) or code == "KONTANTMETOD_CUTOFF_INCOMPLETE"
    hint = _check_hint(check, inputs, rc_output)
    if not escalated and code not in _OWN_WAY_OUT and is_reviewable_vat_check(check, inputs):
      hint = f"{hint} {hints.VAT_CHECK_REVIEW_HINT}"
    kind = "reverse_charge_input_missing" if code in _RC_COMPLETENESS_CODES else "declaration_incomplete"
    blockers.append(_blocker(kind, "high" if escalated else "medium", 1, check["message"], hint, check_code=code))
  # The import-only variant: without RC output there is no RC_INPUT_VAT_MISMATCH to escalate above.
  if no_input_vat_at_all and rc_output <= 0.5:
    blockers.append(
      _blocker(
        "reverse_charge_input_missing",
        "high",
        1,
        "Import: utgående importmoms är bokförd (ruta 60/61/62) men ingen avdragsgill ingående moms alls (ruta 48 är noll)",
        "ML 2023:200: importören redovisar både beräknad utgående moms (2615/2625/2635) och avdragsgill ingående moms (2645).",
      )
    )
  return blockers


def _previous_period_args(period_type: str, year: int, period: int) -> dict[str, Any]:
  if period_type != "yearly" and period > 1:
    return {"period_type": period_type, "year": year, "period": period - 1}
  return {"period_type": period_type, "year": year - 1, "period": {"monthly": 12, "quarterly": 4}.get(period_type, 1)}


async def _previous_rutor(session: AsyncSession, company_id: UUID | str, period: Mapping[str, Any]) -> dict[str, Any] | None:
  previous = _previous_period_args(period["type"], period["year"], period["period"])
  try:
    async with session.begin_nested():
      return cast(dict[str, Any], (await compute_vat_report_with_rutor(session, company_id, previous)).report["rutor"])
  except Exception as err:
    log.warn(
      "previous VAT period unavailable, sanity comparison skipped",
      {"companyId": str(company_id), "previousPeriod": previous, "error": error_message(err)},
    )
    return None


async def _unattributed_eu_sales(session: AsyncSession, company_id: UUID | str, start: str, end: str) -> Sequence[Mapping[str, Any]] | None:
  try:
    async with session.begin_nested():
      return await periodisk_sammanstallning.find_unattributed_eu_sales(session, company_id, start, end)
  except Exception as err:
    log.warn("periodisk sammanställning check unavailable", {"companyId": str(company_id), "error": error_message(err)})
    return None


async def _settlement_drift_blocker(session: AsyncSession, company_id: UUID | str) -> Blocker | None:
  """Moms earlier periods left on 2650/1650: today's state of the books whatever period was asked for, since it asks for a booking that
  can only be made now. A failed read leaves the close check as it was."""
  try:
    async with session.begin_nested():
      return settlement_account_drift_blocker(await compute_settlement_account_drift(session, company_id, today_iso_stockholm()))
  except Exception as err:
    log.warn("settlement account drift unavailable", {"companyId": str(company_id), "error": error_message(err)})
    return None


async def _settings(repository: VatCloseCheckRepository) -> tuple[dict[str, Any] | None, str | None]:
  try:
    return await repository.settings(), None
  except Exception as err:
    return None, error_message(err)


async def _count_unattested(repository: VatCloseCheckRepository, start: str, end: str) -> int:
  """Accounted reads a failed count as none (docs/port/FOLLOWUPS.md)."""
  try:
    return await repository.count_unattested_supplier_invoices(start, end)
  except Exception:
    return 0


def _cadence_blocker(report: VatReport) -> Blocker | None:
  """The period asked for is not of the company's cadence. Medium: moms_period has no history, so the last period of a cadence the
  company switched from is still declared and must not be held back."""
  if not report.not_declaration_period or not report.moms_period:
    return None
  yearly = " och year = året räkenskapsåret slutar" if report.moms_period == "yearly" else ""
  return _blocker(
    "not_declaration_period",
    "medium",
    1,
    report.not_declaration_period,
    f"Kör om med företagets egen period, period_type={report.moms_period}{yearly}. Bytte företaget "
    + "redovisningsperiod efter den här perioden deklareras den ändå enligt den tidigare perioden. Redovisar företaget "
    + "en annan period hos Skatteverket, rätta inställningen med gnubok_update_company_tax_profile (eller Inställningar → Bokföring → Moms och skatt).",
  )


async def compute_vat_close_check(session: AsyncSession, company_id: UUID | str, args: Mapping[str, Any]) -> dict[str, Any]:
  """computeVatCloseCheck: "can I close VAT for this period?" in one answer: the declaration's rutor and payment, the blockers around
  it (`blockers`), the declaration's own findings (`declaration_checks`), the comparison with the previous period (`sanity`,
  advisory), `ready_to_close` and a Swedish `summary`."""
  report = await compute_vat_report_with_rutor(session, company_id, args)
  declaration, period = report.declaration, report.report["period"]
  start, end, year = period["start"], period["end"], period["year"]
  yearly = period["type"] == "yearly"
  repository = VatCloseCheckRepository(session, company_id)

  settings, settings_error = await _settings(repository)
  start_month = settings["fiscal_year_start_month"] if settings else None
  if start_month is not None and not 1 <= start_month <= 12:
    start_month = None
  eu_trade = eu_trade_in_rutor(declaration["rutor"])
  period_has_eu_trade = bool(eu_trade["purchases"] or eu_trade["sales"])
  deadline = _deadline(report, settings, start_month, period_has_eu_trade)
  if deadline is None and not report.not_declaration_period:
    log.warn(
      "VAT deadline unavailable",
      {"companyId": str(company_id), "periodType": period["type"], "hasSettings": settings is not None, "settingsError": settings_error},
    )

  # Kontantmetoden has no attest step: moms is recognised when the invoice is paid, and at the year end by the cut-off, whose own
  # finding says whether it is done. Sending the agent to attest would book nothing (#88).
  cash_method = settings is not None and settings["accounting_method"] == "cash"
  unbooked = (await count_unbooked_bank_transactions(session, company_id, from_date=start, to_date=end))["total"]
  unattested = 0 if cash_method else await _count_unattested(repository, start, end)
  recon, scope = await get_scoped_reconciliation_status(session, company_id, start, end)
  missing_underlag = await _missing_underlag_in_period(session, company_id, start, end)
  unattributed = await _unattributed_eu_sales(session, company_id, start, end) if eu_trade["sales"] else []

  blockers: list[Blocker] = []

  def add(blocker: Blocker | None) -> None:
    if blocker:
      blockers.append(blocker)

  if cadence := _cadence_blocker(report):
    add(cadence)
  elif deadline is None:
    add(
      _blocker(
        "deadline_unavailable",
        "high",
        1,
        "Momsens inlämningsdatum kunde inte fastställas säkert",
        "Kontrollera momsinställningar, deklarationssätt och räkenskapsperiod innan deklarationen lämnas in.",
      )
    )
  if yearly and period_has_eu_trade and not (settings and settings["vat_has_eu_trade"] is True):
    add(
      _blocker(
        "eu_trade_setting_off",
        "medium",
        len(eu_trade["purchases"]) + len(eu_trade["sales"]),
        f"Perioden har handel med andra EU-länder ({format_eu_trade_boxes(eu_trade)}) men inställningen "
        + "Handel med andra EU-länder är av. Med EU-handel ska årsmomsen lämnas tidigare"
        + (f", senast {deadline['label']}" if deadline else "")
        + ". Deadlinelistan flyttar datumet när den nattliga körningen ser EU-handeln i bokföringen, så länge det tidigare datumet inte har passerat.",
        "Slå på vat_has_eu_trade med gnubok_update_company_tax_profile (eller Inställningar → Bokföring → Moms och skatt) så stämmer "
        + "inställningen med bokföringen.",
      )
    )
  # A company with no räkenskapsår recorded falls back to January to December, the wrong period for one on a broken year.
  if yearly and report.period_source == "calendar_fallback" and start_month is not None and start_month != 1:
    add(
      _blocker(
        "fiscal_year_not_found",
        "high",
        1,
        f"Inget räkenskapsår som slutar {year} hittades: perioden föll tillbaka på kalenderåret {start}..{end}, men helårsmoms redovisas "
        + "per räkenskapsår (SFL 26 kap 10-11 §§)",
        f"Företagets räkenskapsår börjar månad {start_month}. Kontrollera räkenskapsåren med gnubok_list_fiscal_periods och ange year = det "
        + "år räkenskapsåret slutar.",
      )
    )
  if unbooked > 0:
    add(
      _blocker(
        "uncategorized_transactions",
        "high",
        unbooked,
        f"{unbooked} banktransaktioner i perioden saknar verifikat",
        hints.UNCATEGORIZED_TRANSACTIONS_HINT,
      )
    )
  if unattested > 0:
    add(
      _blocker(
        "unapproved_supplier_invoices",
        "high",
        unattested,
        f"{unattested} oattesterade leverantörsfakturor i perioden",
        "Attestera via gnubok_approve_supplier_invoice: ingående moms (ruta 48) påverkas.",
      )
    )
  add(_bank_blocker(recon, scope.account_number))
  add(_missing_underlag_blocker(missing_underlag, start, end))
  eu_sale_blockers = _unattributed_eu_sale_blockers(unattributed)
  blockers.extend(eu_sale_blockers)
  add(_shape_detected_blocker(report.excluded_settlement_entries))

  # Everything above is about the bookkeeping around the declaration; this is the declaration itself, by the gate the web and every
  # filing path reads.
  verdict, review_inputs = await vat_filing_verdict_with_reviews(session, company_id, declaration)
  blockers.extend(_declaration_blockers(verdict["checks"], review_inputs))

  sanity = compare_vat_periods(report.report["rutor"], await _previous_rutor(session, company_id, period))
  add(await _settlement_drift_blocker(session, company_id))

  ready = not any(b["severity"] == "high" for b in blockers) and not verdict["blocked"]
  net_due = build_filed_amounts(declaration["rutor"])["net"]
  return {
    "period": {**period, "source": report.period_source},
    "period_label": report.report["period_label"],
    "rutor": report.report["rutor"],
    "payment": {
      "net_due": net_due,
      "direction": "pay" if net_due > 0 else "refund" if net_due < 0 else "zero",
      "deadline": deadline["date"] if deadline else None,
      "deadline_label": deadline["label"] if deadline else None,
      "moms_period": settings["moms_period"] if settings else None,
    },
    "blockers": blockers,
    "declaration_checks": to_completeness_findings(verdict["checks"], review_inputs),
    "sanity": sanity,
    "ready_to_close": ready,
    "summary": _summary(
      ready=ready,
      net_due=net_due,
      deadline=deadline,
      anomalies=len(sanity["anomalies"]),
      blockers=blockers,
      verdict=verdict,
      eu_sale_blockers=eu_sale_blockers,
      off_cadence=report.not_declaration_period is not None,
    ),
  }


def _summary(
  *,
  ready: bool,
  net_due: Decimal,
  deadline: Mapping[str, str] | None,
  anomalies: int,
  blockers: Sequence[Blocker],
  verdict: VatFilingVerdict,
  eu_sale_blockers: Sequence[Blocker],
  off_cadence: bool,
) -> str:
  if not ready:
    high = sum(b["severity"] == "high" for b in blockers)
    if not verdict["blocked"]:
      return f"Inte klart: {high} kritiska blockerare."
    errors = sum(check["status"] == "ERROR" for check in verdict["checks"])
    return f"Inte klart: deklarationsunderlaget är ofullständigt ({errors} fel), {high} kritiska blockerare totalt."
  # Neither finding stops the close, but "klart" must not read as "nothing for the periodisk sammanställning" (crm#1362).
  notes = ""
  if missing := next((b for b in eu_sale_blockers if b["severity"] != "high"), None):
    count = missing["count"]
    notes = (
      f" Periodisk sammanställning: {count} EU-försäljning{'' if count == 1 else 'ar'} i ruta 39 saknar köpare."
      if count > 0
      else " Periodisk sammanställning kunde inte stämmas av."
    )
  if off_cadence:
    notes += " Perioden är ingen deklarationsperiod enligt moms_period och har inget inlämningsdatum (not_declaration_period)."
  if anomalies:
    return f"Klart för stängning men {anomalies} avvikelse(r) att granska.{notes}"
  net = f"Moms att betala: {net_due} kr" if net_due > 0 else f"Moms att få tillbaka: {abs(net_due)} kr" if net_due < 0 else "Noll i moms"
  return f"Klart för stängning. {net}.{f' Inlämning senast {deadline["label"]}.' if deadline else ''}{notes}"
