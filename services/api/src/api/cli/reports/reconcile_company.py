"""The checks of reports.script.01 (scripts/reconcile-reports.ts): one company, year by year. The amounts are the reports' own Decimals,
so a sum here is exact where the TS rounded a sum of doubles; both land on the same öre."""

import time
from collections.abc import Callable
from decimal import Decimal
from typing import Any

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.bas_data.result_accounts import is_arets_resultat_account
from api.bookkeeping.period_service import resolve_previous_fiscal_period
from api.bookkeeping.rows import pg_error_message
from api.cli.reports.reconcile_repository import ReconcileRepository
from api.cli.reports.reconcile_types import ZERO, CompanyBooks, CompanyMeta, CompanyResult, Line, Period, off, total
from api.cli.reports.reconcile_vat import check_vat
from api.closing.year_end_entries import result_closing_entry_ids, year_end_chain_entry_ids
from api.companies.entity_type import is_entity_type, result_closing_accounts
from api.money import round_ore
from api.reports.balance_sheet import EQUITY_SECTION_TITLE, balance_sheet_from_trial_balance
from api.reports.balansrapport import generate_balansrapport
from api.reports.continuity_check import validate_balance_continuity
from api.reports.general_ledger import generate_general_ledger
from api.reports.income_statement import generate_income_statement
from api.reports.resultatrapport import generate_resultatrapport
from api.reports.trial_balance import TrialBalanceRow, fetch_trial_balance_chart, generate_trial_balance


def error_message(error: Exception) -> str:
  return pg_error_message(error) if isinstance(error, DBAPIError) else str(error)


async def reconcile_company(session: AsyncSession, company: CompanyMeta, requests: Callable[[], int]) -> CompanyResult:
  """Each check runs in a savepoint: one that fails is a finding, and the next still reads. `requests` counts the statements sent
  so far, by every company running at the time."""
  started, requests_before = time.monotonic(), requests()
  repository = ReconcileRepository(session)
  periods = await repository.periods(company["id"])
  chart = await fetch_trial_balance_chart(session, company["id"])
  books = CompanyBooks(company, periods, await repository.ib_entries(company["id"]))

  for p in periods:
    try:
      async with session.begin_nested():
        await _reconcile_period(session, books, p, chart)
    except Exception as error:
      books.find(p, "report_error", "report_threw", ZERO, {"message": error_message(error)})

  # Continuity needs every year's saldobalans, so it runs after the loop.
  for p in periods:
    try:
      async with session.begin_nested():
        await _check_continuity(session, repository, books, p)
    except Exception as error:
      books.find(p, "report_error", "continuity_threw", ZERO, {"message": error_message(error)})

  if company["vat_registered"] and company["moms_period"] in ("monthly", "quarterly", "yearly"):
    try:
      async with session.begin_nested():
        await check_vat(session, repository, books)
    except Exception as error:
      books.find(None, "report_error", "vat_threw", ZERO, {"message": error_message(error)})

  return {
    "company": company,
    "periods": [
      {
        **{key: p[key] for key in ("id", "name", "period_start", "period_end", "is_closed")},
        "entries": len({line.entry_id for line in books.lines_by_period.get(p["id"], [])}),
      }
      for p in periods
    ],
    "findings": books.findings,
    "ms": round((time.monotonic() - started) * 1000),
    "requests": requests() - requests_before,
  }


# ── Per fiscal year ───────────────────────────────────────────────────────


def _class(row: TrialBalanceRow) -> int:
  return row["account_class"] or 0


def _is_result(row: TrialBalanceRow) -> bool:
  return 3 <= _class(row) <= 8


def _opening(row: TrialBalanceRow) -> Decimal:
  """The IB, debit minus credit."""
  return row["opening_debit"] - row["opening_credit"]


def _closing(row: TrialBalanceRow) -> Decimal:
  """The UB, debit minus credit."""
  return row["closing_debit"] - row["closing_credit"]


async def _reconcile_period(session: AsyncSession, books: CompanyBooks, p: Period, chart: list[dict[str, Any]]) -> None:
  company_id = books.company["id"]
  # Saldobalans exactly as /reports/trial-balance serves it.
  tb = await generate_trial_balance(session, company_id, p["id"], closing_entry="include", chart=chart)
  rows: list[TrialBalanceRow] = tb["rows"]
  books.tb_by_period[p["id"]] = rows

  # Huvudbok exactly as /reports/general-ledger serves it.
  gl = await generate_general_ledger(session, company_id, p["id"])
  lines = [
    Line(account["account_number"], line["date"], line["journal_entry_id"], line["source_type"], line["debit"], line["credit"])
    for account in gl["accounts"]
    for line in account["lines"]
  ]
  books.lines_by_period[p["id"]] = lines
  if not rows and not lines:
    return

  _check_entry_dates(books, p, lines)

  # Balansräkning from the same saldobalans (what generate_balance_sheet does).
  bs = balance_sheet_from_trial_balance(rows)
  ub_imbalance = round_ore(tb["totalDebit"] - tb["totalCredit"])
  _check_ledger_balance(books, p, rows, lines, bs, ub_imbalance)
  _check_trial_balance_against_ledger(books, p, rows, gl["accounts"])
  _check_balance_sheet(books, p, rows, bs)

  statement = await generate_income_statement(session, company_id, p["id"])
  closing_ids = {str(i) for i in await result_closing_entry_ids(session, company_id, p["id"])}
  # What 'exclude-all-year-end' leaves out, read from the one definition the reports use: the year_end chain plus a resultatavslut
  # booked elsewhere.
  year_end = {str(i) for i in await year_end_chain_entry_ids(session, company_id, p["id"])}
  _check_income_statement(books, p, rows, lines, statement, year_end)

  rapport = await generate_resultatrapport(session, company_id, p["id"])
  _check_resultatrapport(books, p, rows, lines, statement, rapport, year_end)

  balansrapport = await generate_balansrapport(session, company_id, p["id"])
  _check_balansrapport(books, p, bs, balansrapport, statement, rapport, ub_imbalance)

  _check_result_against_equity(books, p, rows, lines, bs, statement, closing_ids, year_end)


def _check_entry_dates(books: CompanyBooks, p: Period, lines: list[Line]) -> None:
  """Verifikat dated outside the year they are booked in."""
  outside: dict[str, dict[str, Any]] = {}
  for line in lines:
    if line.date < p["period_start"] or line.date > p["period_end"]:
      entry = outside.setdefault(line.entry_id, {"id": line.entry_id, "date": line.date, "source_type": line.source_type, "gross": ZERO})
      entry["gross"] = round_ore(entry["gross"] + line.debit)
  if outside:
    gross = total(entry["gross"] for entry in outside.values())
    books.find(p, "entry_outside_year", "entry_date_outside_fiscal_year", gross, {"entries": len(outside), "examples": list(outside.values())[:10]})


def _check_ledger_balance(books: CompanyBooks, p: Period, rows: list[TrialBalanceRow], lines: list[Line], bs: dict[str, Any], ub_imbalance: Decimal) -> None:
  """Debet = kredit, split into IB and period."""
  ib_imbalance = round_ore(total(_opening(r) for r in rows))
  period_imbalance = round_ore(total(r["period_debit"] - r["period_credit"] for r in rows))
  bs_diff = round_ore(bs["total_assets"] - bs["total_equity_liabilities"])
  if not off(ub_imbalance) and not off(bs_diff):
    return

  # Earlier years whose result is still on their result accounts. The derived IB carries those on the closing account
  # (PRIOR_OPENING_BALANCE_LINES), so a match here means the carry missed them: lines dated outside every fiscal year.
  untransferred = []
  for period_id, earlier in books.tb_by_period.items():
    if period_id == p["id"]:
      continue
    pl_net = round_ore(total(-_closing(r) for r in earlier if _is_result(r)))
    if off(pl_net):
      untransferred.append({"period_id": period_id, "pl_net": pl_net})
  untransferred_sum = round_ore(total(u["pl_net"] for u in untransferred))
  # The derived IB keeps the earliest IB verifikat per ACCOUNT unless the account has activity before it, so an IB verifikat on
  # top of history (or two IB verifikat) can leave part of one in it. It also reads by DATE, while every year's saldobalans reads
  # by fiscal_period_id.
  prior_ib = [e["entry_date"] for e in books.ib_entries if e["status"] == "posted" and e["entry_date"] < p["period_start"]]
  earliest_ib = min(prior_ib, default=None)
  # Years are processed in date order, so every other year loaded so far is earlier: its lines dated from this year on are missing
  # from the derived IB, and this year's lines dated before it are in it twice.
  misdated = sum(1 for line in lines if line.date < p["period_start"])
  history_before_ib = False
  for period_id, period_lines in books.lines_by_period.items():
    if period_id == p["id"]:
      continue
    for line in period_lines:
      if line.date >= p["period_start"]:
        misdated += 1
      if earliest_ib and line.source_type != "opening_balance" and line.date < earliest_ib:
        history_before_ib = True

  if off(period_imbalance):
    cause = "period_entries_unbalanced"
  elif untransferred and not off(bs_diff - untransferred_sum):
    cause = "untransferred_prior_result"
  elif p["opening_balance_entry_id"]:
    cause = "ib_verifikat_unbalanced_in_balance_classes"
  elif misdated > 0:
    cause = "entry_outside_fiscal_year"
  elif len(prior_ib) > 1:
    cause = "derived_ib_mixes_several_ib_verifikat"
  elif len(prior_ib) == 1 and history_before_ib:
    cause = "derived_ib_mixes_ib_verifikat_and_history"
  elif untransferred:
    cause = "untransferred_prior_result_partial"
  else:
    cause = "derived_ib_unbalanced"
  diagnosis = bs.get("imbalance_diagnosis")
  books.find(
    p,
    "ledger_balance",
    cause,
    bs_diff,
    {
      "tb_ub_debit_minus_credit": ub_imbalance,
      "tb_ib_debit_minus_credit": ib_imbalance,
      "tb_period_debit_minus_credit": period_imbalance,
      "bs_total_assets": bs["total_assets"],
      "bs_total_equity_liabilities": bs["total_equity_liabilities"],
      "has_ob_entry": bool(p["opening_balance_entry_id"]),
      "posted_ib_verifikat_before_year": len(prior_ib),
      "misdated_lines_affecting_ib": misdated,
      "history_before_ib_verifikat": history_before_ib,
      "untransferred_sum": untransferred_sum,
      "untransferred": untransferred,
      **({"diagnosis": diagnosis["message"]} if diagnosis else {}),
    },
  )


def _check_trial_balance_against_ledger(books: CompanyBooks, p: Period, rows: list[TrialBalanceRow], accounts: list[dict[str, Any]]) -> None:
  """tb_vs_gl: per account IB, debet, kredit, UB."""
  in_ledger = {a["account_number"]: a for a in accounts}
  in_balance = {r["account_number"]: r for r in rows}
  disagreeing: list[dict[str, Any]] = []
  largest = ZERO
  for account in dict.fromkeys([*in_ledger, *in_balance]):
    t, g = in_balance.get(account), in_ledger.get(account)
    diffs: dict[str, Decimal] = {}
    for name, balance, ledger in (
      ("ib", round_ore(_opening(t)) if t else ZERO, g["opening_balance"] if g else ZERO),
      ("debit", t["period_debit"] if t else ZERO, g["total_debit"] if g else ZERO),
      ("credit", t["period_credit"] if t else ZERO, g["total_credit"] if g else ZERO),
      ("ub", round_ore(_closing(t)) if t else ZERO, g["closing_balance"] if g else ZERO),
    ):
      if off(balance - ledger):
        diffs[name] = round_ore(balance - ledger)
        largest = max(largest, abs(balance - ledger))
    if diffs:
      disagreeing.append({"account": account, **diffs})
  if disagreeing:
    books.find(p, "tb_vs_gl", "unexplained", largest, {"accounts": disagreeing[:50], "count": len(disagreeing)})


def _check_balance_sheet(books: CompanyBooks, p: Period, rows: list[TrialBalanceRow], bs: dict[str, Any]) -> None:
  """bs_vs_tb: totals by account number, independent of the chart's class."""
  assets = total(_closing(r) for r in rows if r["account_number"][:1] == "1")
  # Class 2, and the result computed from everything outside class 1-2.
  rest = -total(_closing(r) for r in rows if r["account_number"][:1] != "1")
  asset_diff = round_ore(bs["total_assets"] - assets)
  equity_diff = round_ore(bs["total_equity_liabilities"] - rest)
  if not off(asset_diff) and not off(equity_diff):
    return
  mismatched = [
    {"account": r["account_number"], "chart_class": r["account_class"], "ub": round_ore(_closing(r))}
    for r in rows
    if str(r["account_class"]) != r["account_number"][:1]
  ]
  books.find(
    p,
    "bs_vs_tb",
    "chart_class_differs_from_account_number" if mismatched else "unexplained",
    asset_diff or equity_diff,
    {"assets_diff": asset_diff, "equity_liabilities_diff": equity_diff, "mismatched": mismatched},
  )


def _class_reader(rows: list[TrialBalanceRow]) -> Callable[[str], int]:
  """The chart's class of an account; its first digit when it has none."""
  chart = {r["account_number"]: r["account_class"] for r in rows}

  def class_of(account: str) -> int:
    known = chart.get(account)
    return known if known is not None else int(account[0]) if account[:1] in tuple("0123456789") else 0

  return class_of


def _check_income_statement(
  books: CompanyBooks, p: Period, rows: list[TrialBalanceRow], lines: list[Line], statement: dict[str, Any], year_end: set[str]
) -> None:
  """is_vs_ledger: per class 3-8 account (8999 excluded, as the report does), IB + movement outside the year-end chain, in the
  report's sign."""
  class_of = _class_reader(rows)
  reported_by_account: dict[str, Decimal] = {
    row["account_number"]: row["amount"]
    for sections in ("revenue_sections", "expense_sections", "financial_sections")
    for section in statement[sections]
    for row in section["rows"]
  }
  expected_net: dict[str, Decimal] = {}
  for r in rows:
    if _is_result(r) and not is_arets_resultat_account(r["account_number"]):
      expected_net[r["account_number"]] = expected_net.get(r["account_number"], ZERO) - _opening(r)
  for line in lines:
    if 3 <= class_of(line.account) <= 8 and not is_arets_resultat_account(line.account) and line.entry_id not in year_end:
      expected_net[line.account] = expected_net.get(line.account, ZERO) + line.net

  diffs: list[dict[str, Any]] = []
  for account, net in expected_net.items():
    expected = round_ore(-net if 4 <= class_of(account) <= 7 else net)
    reported = reported_by_account.get(account, ZERO)
    if off(expected - reported):
      diffs.append({"account": account, "expected": expected, "reported": reported})
  for account, reported in reported_by_account.items():
    if account not in expected_net and off(reported):
      diffs.append({"account": account, "expected": ZERO, "reported": reported})
  ledger_net = total(expected_net.values())
  if diffs or off(statement["net_result"] - ledger_net):
    books.find(
      p,
      "is_vs_ledger",
      "unexplained",
      statement["net_result"] - ledger_net,
      {"is_net_result": statement["net_result"], "ledger_net": round_ore(ledger_net), "accounts": diffs[:50]},
    )


def _check_resultatrapport(
  books: CompanyBooks,
  p: Period,
  rows: list[TrialBalanceRow],
  lines: list[Line],
  statement: dict[str, Any],
  rapport: dict[str, Any],
  year_end: set[str],
) -> None:
  diff = round_ore(rapport["net_result_current"] - statement["net_result"])
  if not off(diff):
    return
  on_8999 = total(line.net for line in lines if is_arets_resultat_account(line.account) and line.entry_id not in year_end)
  result_ib = -total(_opening(r) for r in rows if _is_result(r) and not is_arets_resultat_account(r["account_number"]))
  explained = round_ore(on_8999 - result_ib)
  if not off(diff - on_8999):
    cause = "resultatrapport_includes_8999"
  elif not off(diff - explained):
    cause = "8999_and_result_account_ib"
  else:
    cause = "unexplained"
  books.find(
    p,
    "rr_vs_is",
    cause,
    diff,
    {
      "rr_net": rapport["net_result_current"],
      "is_net": statement["net_result"],
      "on_8999": round_ore(on_8999),
      "result_account_ib": round_ore(result_ib),
      "unexplained": round_ore(diff - explained),
    },
  )


def _computed_result_row(bs: dict[str, Any]) -> Decimal:
  """The computed result: the one row without an account number, inside Eget kapital."""
  return next((row["amount"] for section in bs["equity_liability_sections"] for row in section["rows"] if row["account_number"] == ""), ZERO)


def _check_balansrapport(
  books: CompanyBooks, p: Period, bs: dict[str, Any], br: dict[str, Any], statement: dict[str, Any], rapport: dict[str, Any], ub_imbalance: Decimal
) -> None:
  computed = _computed_result_row(bs)
  asset_diff = round_ore(br["total_assets_ub"] - bs["total_assets"])
  equity_diff = round_ore(-br["total_equity_liabilities_ub"] - (bs["total_equity_liabilities"] - computed))
  result_diff = round_ore(br["beraknat_resultat"] - computed)
  if not off(asset_diff) and not off(equity_diff) and not off(result_diff):
    return
  only_the_imbalance = not off(asset_diff) and not off(equity_diff) and not off(result_diff - ub_imbalance)
  books.find(
    p,
    "br_vs_bs",
    "balansrapport_puts_imbalance_in_beraknat_resultat" if only_the_imbalance else "unexplained",
    next((diff for diff in (asset_diff, equity_diff) if off(diff)), result_diff),
    {
      "assets_diff": asset_diff,
      "equity_liabilities_diff": equity_diff,
      "br_beraknat_resultat": br["beraknat_resultat"],
      "bs_arets_resultat": computed,
      "rr_net": rapport["net_result_current"],
      "is_net": statement["net_result"],
      "tb_imbalance": ub_imbalance,
    },
  )


def _check_result_against_equity(
  books: CompanyBooks,
  p: Period,
  rows: list[TrialBalanceRow],
  lines: list[Line],
  bs: dict[str, Any],
  statement: dict[str, Any],
  closing_ids: set[str],
  year_end: set[str],
) -> None:
  """result_vs_equity: ΔEK on the balansräkning (Eget kapital + beräknat resultat, end minus start) less owner/capital movements
  must equal the resultaträkning's årets resultat. A result transfer is a verifikat with a result-account line (class 3-8) and a
  line on årets resultat (2099/2019/2069, the set result_closing_entry_ids uses); its årets-resultat lines are the result reaching
  equity. Every other 20xx line is an owner/capital movement."""
  class_of = _class_reader(rows)

  def is_equity(line: Line) -> bool:
    return class_of(line.account) == 2 and line.account.startswith("20")

  def is_result(line: Line) -> bool:
    return 3 <= class_of(line.account) <= 8

  equity_start = round_ore(-total(_opening(r) for r in rows if (_class(r) == 2 and r["account_number"].startswith("20")) or _class(r) not in (1, 2)))
  # The Eget kapital subtotal already includes the computed result.
  equity_end = round_ore(next((s["subtotal"] for s in bs["equity_liability_sections"] if s["title"] == EQUITY_SECTION_TITLE), ZERO))
  by_entry: dict[str, list[Line]] = {}
  for line in lines:
    by_entry.setdefault(line.entry_id, []).append(line)
  owner_movements = transferred = ZERO
  transfers_outside_rpc: list[str] = []
  parts = dict.fromkeys(
    (
      "year_end_entries_left_out_of_resultatrakning",
      "resultatavslut_outside_year_end_inside_resultatrakning",
      "result_transfer_other",
      "on_8999_outside_result_transfer",
      "non_standard_accounts",
      "result_account_ib",
    ),
    ZERO,
  )
  for entry_id, entry_lines in by_entry.items():
    in_year_end = entry_id in year_end
    has_equity = any(is_equity(line) for line in entry_lines)
    # A result transfer moves the year's result into equity. Through 8999 (the SIE/Fortnox omföring): the amount is what leaves
    # 8999, whatever else the verifikat books (skatt, vinstdisposition through 2099). Straight from the result accounts (our own
    # resultatavslut, a shape match of result_closing_entry_ids, the year's linked closing): the amount is what leaves the result
    # accounts. Every 20xx line beyond the transferred amount is an owner or intra-equity movement.
    transfer: Decimal | None = None
    if has_equity and any(is_arets_resultat_account(line.account) for line in entry_lines):
      transfer = -total(line.net for line in entry_lines if is_arets_resultat_account(line.account))
    elif has_equity and any(map(is_result, entry_lines)) and (entry_id in closing_ids or entry_id == p["closing_entry_id"] or in_year_end):
      transfer = -total(line.net for line in entry_lines if is_result(line))
    if transfer is not None:
      if entry_id not in closing_ids:
        transfers_outside_rpc.append(entry_id)
      transferred += transfer
      owner_movements -= transfer
    contribution = transfer if transfer is not None else ZERO
    books_other_result = False
    year_end_result = on_8999 = ZERO
    for line in entry_lines:
      klass = class_of(line.account)
      if is_equity(line):
        owner_movements += line.net
      elif klass in (1, 2):
        continue
      elif is_arets_resultat_account(line.account):
        if transfer is not None:
          contribution += line.net
        else:
          on_8999 += line.net
      elif 3 <= klass <= 8:
        if in_year_end:
          if transfer is not None:
            contribution += line.net
          else:
            year_end_result += line.net
        books_other_result = books_other_result or line.net != 0
      elif transfer is not None:
        contribution += line.net
      else:
        parts["non_standard_accounts"] += line.net
    if transfer is not None and off(contribution):
      outside = not in_year_end and books_other_result
      parts["resultatavslut_outside_year_end_inside_resultatrakning" if outside else "result_transfer_other"] += contribution
    # A year_end verifikat that only moves the result accounts onto 8999 nets to nothing here; anything else it books is left out
    # of the report.
    if off(year_end_result + on_8999):
      parts["year_end_entries_left_out_of_resultatrakning"] += year_end_result
      parts["on_8999_outside_result_transfer"] += on_8999
  parts["result_account_ib"] += total(_opening(r) for r in rows if _is_result(r) and not is_arets_resultat_account(r["account_number"]))

  residual = round_ore(equity_end - equity_start - owner_movements - statement["net_result"])
  if not off(residual):
    return
  explained = round_ore(total(parts.values()))
  rounded = {name: round_ore(amount) for name, amount in parts.items()}
  books.find(
    p,
    "result_vs_equity",
    "unexplained" if off(residual - explained) else "+".join(name for name, amount in rounded.items() if off(amount)),
    residual,
    {
      "is_net_result": statement["net_result"],
      "equity_start": equity_start,
      "equity_end": equity_end,
      "owner_movements": round_ore(owner_movements),
      "result_transferred_to_equity": round_ore(transferred),
      **rounded,
      "unexplained": round_ore(residual - explained),
      "is_closed": p["is_closed"],
      "transfers_not_in_result_closing_entry_ids": transfers_outside_rpc[:10],
    },
  )


# ── continuity: IB(year) = UB(year before) ────────────────────────────────


async def _check_continuity(session: AsyncSession, repository: ReconcileRepository, books: CompanyBooks, p: Period) -> None:
  company = books.company
  rows = books.tb_by_period.get(p["id"])
  if rows is None:
    return
  previous = await resolve_previous_fiscal_period(session, company["id"], p)

  ib: dict[str, Decimal] = {}
  result_ib: list[dict[str, Any]] = []
  for r in rows:
    net = round_ore(_opening(r))
    if r["account_number"][:1] in ("1", "2"):
      ib[r["account_number"]] = net
    elif off(net):
      result_ib.append({"account": r["account_number"], "ib": net})
  if result_ib:
    books.find(
      p,
      "continuity",
      "result_account_has_opening_balance",
      total(x["ib"] for x in result_ib),
      {"accounts": result_ib[:50], "ob_entry": p["opening_balance_entry_id"]},
    )

  if previous is None:
    return
  previous_id = str(previous["id"])
  previous_rows = books.tb_by_period.get(previous_id)
  if previous_rows is None:
    return
  previous_period = next((x for x in books.periods if x["id"] == previous_id), None)

  ub: dict[str, Decimal] = {}
  previous_result = ZERO
  for r in previous_rows:
    net = round_ore(_closing(r))
    if r["account_number"][:1] in ("1", "2"):
      ub[r["account_number"]] = net
    else:
      previous_result -= net
  # A year left unclosed opens the next on the form's closing account (PRIOR_OPENING_BALANCE_LINES): read it as closed, as the
  # app's check does.
  if off(previous_result) and is_entity_type(company["entity_type"]):
    closing = str(result_closing_accounts(company["entity_type"])["closing"])
    ub[closing] = round_ore(ub.get(closing, ZERO) - previous_result)

  diffs: list[dict[str, Any]] = []
  for account in dict.fromkeys([*ib, *ub]):
    prior, opened = ub.get(account, ZERO), ib.get(account, ZERO)
    if off(prior - opened):
      diffs.append({"account": account, "prev_ub": prior, "ib": opened, "diff": round_ore(opened - prior)})

  # The app's own continuity check (year-end readiness) for comparison.
  app_check: dict[str, Any] | None = None
  try:
    async with session.begin_nested():
      result = await validate_balance_continuity(session, company["id"], p["id"])
    app_check = {"valid": result["valid"], "discrepancies": len(result["discrepancies"])}
  except Exception as error:
    books.find(p, "report_error", "continuity_check_threw", ZERO, {"message": error_message(error)})

  if not diffs:
    if app_check and not app_check["valid"]:
      books.find(p, "continuity", "app_continuity_check_disagrees", ZERO, {"app_discrepancies": app_check["discrepancies"]})
    return

  equity_diff = round_ore(total(x["diff"] for x in diffs if x["account"].startswith("20")))
  only_equity = all(x["account"].startswith("20") for x in diffs)
  outside_into_year = sum(1 for line in books.lines_by_period.get(p["id"], []) if line.date < p["period_start"])
  previous_end = previous_period["period_end"] if previous_period else "9999"
  outside_into_previous = sum(1 for line in books.lines_by_period.get(previous_id, []) if line.date > previous_end)

  # Evidence for the cause.
  ob_info: dict[str, Any] | None = None
  previous_changed_after_ob = False
  if p["opening_balance_entry_id"]:
    ob_info = await repository.ib_entry(company["id"], p["opening_balance_entry_id"])
    if ob_info:
      previous_changed_after_ob = await repository.booked_after(company["id"], previous_id, ob_info["id"])

  # Posted IB verifikat per year: the saldobalans counts every unlinked one as period activity, the derived IB keeps only the
  # earliest per account.
  ib_in_year, ib_in_previous = (
    sum(1 for e in books.ib_entries if e["fiscal_period_id"] == period_id and e["status"] == "posted") for period_id in (p["id"], previous_id)
  )

  if outside_into_year > 0 or outside_into_previous > 0:
    cause = "entry_outside_fiscal_year"
  elif ib_in_year > 1 or ib_in_previous > 1:
    cause = "several_ib_verifikat_in_one_year"
  elif only_equity and not off(equity_diff - previous_result) and off(previous_result):
    cause = "ib_carries_result_not_closed_in_prior_year"
  elif p["opening_balance_entry_id"] and previous_changed_after_ob:
    cause = "prior_year_changed_after_ib_was_booked"
  elif p["opening_balance_entry_id"] and ob_info and ob_info["import_batch_id"]:
    cause = "imported_ib_differs_from_prior_ub"
  elif p["opening_balance_entry_id"]:
    cause = "ib_verifikat_differs_from_prior_ub"
  else:
    cause = "derived_ib_differs"

  net_of_diffs = round_ore(total(x["diff"] for x in diffs))
  diffs.sort(key=lambda x: -abs(x["diff"]))
  books.find(
    p,
    "continuity",
    cause,
    diffs[0]["diff"],
    {
      "accounts": diffs[:50],
      "count": len(diffs),
      "net_of_diffs": net_of_diffs,
      "equity_diff": equity_diff,
      "prior_year_result_left_on_result_accounts": round_ore(previous_result),
      "prior_period_id": previous_id,
      "prior_closed": previous_period["is_closed"] if previous_period else None,
      "ob_entry": ob_info,
      "prior_changed_after_ob": previous_changed_after_ob,
      "lines_dated_before_year": outside_into_year,
      "prior_lines_dated_after_year": outside_into_previous,
      "ib_verifikat_in_year": ib_in_year,
      "ib_verifikat_in_prior_year": ib_in_previous,
      "app_check": app_check,
    },
  )
