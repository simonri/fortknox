"""Which open bank rows pay out a booked salary run's net pay, and which pay salary with no booked run near them
(crm#1462; port of src/lib/transactions/salary-run-payouts.ts, ported early by banking.delta.03).

A booked salary run's verifikat credits the company's bank account with the run's total net pay, so the bank row that
pays it out is already booked by that verifikat: the row is linked to it, never categorized. Booking it as "Lön
(netto)" a second time counts the salary twice.

Proposals only, read only, and only for salary runs: a run's verifikat is the one voucher whose bank leg is known to be
a payout, so naming it never attributes an arbitrary hand-posted verifikat to a bank row. The link itself goes through
the ordinary reconciliation link path, which revalidates everything at click time.
"""

from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from datetime import date
from typing import Any, TypedDict

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.bank_leg import is_cash_ledger
from api.bookkeeping.rows import pg_row
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.dates import add_days_iso
from api.currency.currency_utils import is_ledger_currency
from api.money import js_math_round, to_double

SALARY_PAYOUT_WINDOW_DAYS = 7
"""The window, in days either side, a payout may sit from the run's payment date."""


class SalaryRunPayout(TypedDict):
  journal_entry_id: str
  salary_run_id: str
  voucher: str | None
  """"L12" when the verifikat has a number, else None."""
  entry_date: str
  period: str
  """The run's period, "2026-10"."""


@dataclass(slots=True)
class SalaryRunPayouts:
  links: dict[str, SalaryRunPayout] = field(default_factory=dict)
  """Open outbound rows that pay out a booked run's net pay, by transaction id."""
  without_run: set[str] = field(default_factory=set)
  """Open outbound rows with no salary run (booked or not) paid within the window, in a company that has active
  employees: a row booked as net salary there should wait for the run."""


def _ore(amount: Any) -> float:
  return js_math_round(to_double(amount if amount is not None else 0) * 100)


def _day_distance(a: str, b: str) -> int:
  return abs((date.fromisoformat(a) - date.fromisoformat(b)).days)


def _is_open_payout_candidate(tx: Mapping[str, Any]) -> bool:
  """An open row that may be a salary payout: money out, in the ledger currency, not booked, not ignored."""
  if not _ore(tx["amount"]) < 0:
    return False
  if tx.get("journal_entry_id") or tx.get("is_ignored"):
    return False
  currency = tx.get("currency")
  return is_ledger_currency(currency.upper() if currency else None)


async def _select(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  return [pg_row(r) for r in (await session.execute(text(sql), params)).mappings().all()]


async def find_salary_run_payouts(
  session: AsyncSession, company_id: Any, transactions: Sequence[Mapping[str, Any]], without_run_for: AbstractSet[str] = frozenset()
) -> SalaryRunPayouts:
  """The salary-run payouts among `transactions`. Reads nothing when no row is an open outbound row in the ledger
  currency; otherwise one salary_runs read, and the verifikat, lines, links and cash accounts only when a booked run
  sits in the window. `without_run_for` names the rows to check for a missing run (the ones a net-salary booking was
  proposed for); the employee count is read only when one of them has no run nearby."""
  found = SalaryRunPayouts()
  asked = [tx for tx in transactions if _is_open_payout_candidate(tx)]
  if not asked:
    return found

  dates = sorted(str(tx["date"]) for tx in asked)
  runs = await _select(
    session,
    """
      SELECT id, period_year, period_month, payment_date, salary_entry_id FROM salary_runs
      WHERE company_id = :c AND payment_date >= CAST(CAST(:from AS text) AS date) AND payment_date <= CAST(CAST(:to AS text) AS date)
    """,
    {"c": company_id, "from": add_days_iso(dates[0], -SALARY_PAYOUT_WINDOW_DAYS), "to": add_days_iso(dates[-1], SALARY_PAYOUT_WINDOW_DAYS)},
  )

  # A row asked about that has no run of any status paid near it.
  lonely = [
    str(tx["id"])
    for tx in asked
    if str(tx["id"]) in without_run_for and not any(_day_distance(r["payment_date"], str(tx["date"])) <= SALARY_PAYOUT_WINDOW_DAYS for r in runs)
  ]
  if lonely:
    employed = (await session.execute(text("SELECT 1 FROM employees WHERE company_id = :c AND is_active = true LIMIT 1"), {"c": company_id})).first()
    if employed is not None:
      found.without_run.update(lonely)

  run_by_entry = {r["salary_entry_id"]: r for r in runs if r["salary_entry_id"]}
  if not run_by_entry:
    return found
  params = {"c": company_id, "ids": list(run_by_entry)}
  entries = {
    e["id"]: e
    for e in await _select(
      session,
      """
        SELECT id, voucher_series, voucher_number, entry_date FROM journal_entries
        WHERE company_id = :c AND status = 'posted' AND id = ANY(CAST(:ids AS uuid[]))
      """,
      params,
    )
  }
  lines = await _select(
    session,
    """
      SELECT l.journal_entry_id, l.account_number, l.credit_amount FROM journal_entry_lines l
      JOIN journal_entries e ON e.id = l.journal_entry_id
      WHERE e.company_id = :c AND l.journal_entry_id = ANY(CAST(:ids AS uuid[])) AND l.credit_amount > 0
    """,
    params,
  )
  # A verifikat another bank row already books is paid out: never offered twice.
  taken = {
    r["journal_entry_id"]
    for r in await _select(
      session,
      """
        SELECT journal_entry_id FROM transactions WHERE company_id = :c AND journal_entry_id = ANY(CAST(:ids AS uuid[]))
        UNION SELECT journal_entry_id FROM transaction_voucher_links WHERE company_id = :c AND journal_entry_id = ANY(CAST(:ids AS uuid[]))
      """,
      params,
    )
  }
  cash_account_ids = list({str(tx["cash_account_id"]) for tx in asked if tx.get("cash_account_id")})
  ledger_of = (
    {
      r["id"]: r["ledger_account"]
      for r in await _select(
        session,
        "SELECT id, ledger_account FROM cash_accounts WHERE company_id = :c AND id = ANY(CAST(:ids AS uuid[]))",
        {"c": company_id, "ids": cash_account_ids},
      )
    }
    if cash_account_ids
    else {}
  )

  def on_account(tx: Mapping[str, Any], account: str) -> bool:
    ledger = ledger_of.get(str(tx["cash_account_id"])) if tx.get("cash_account_id") else None
    return not ledger or ledger == account

  # Each open net-pay leg goes to the closest asked row on the same bank account with the same öre: one payout, one row.
  legs = sorted(
    (line for line in lines if is_cash_ledger(line["account_number"]) and line["journal_entry_id"] in entries and line["journal_entry_id"] not in taken),
    key=lambda line: (line["journal_entry_id"], line["account_number"]),
  )
  for leg in legs:
    entry = entries[leg["journal_entry_id"]]
    run = run_by_entry[leg["journal_entry_id"]]
    matches = [
      (_day_distance(str(tx["date"]), entry["entry_date"]), str(tx["id"]))
      for tx in asked
      if str(tx["id"]) not in found.links and -_ore(tx["amount"]) == _ore(leg["credit_amount"]) and on_account(tx, leg["account_number"])
    ]
    distance, tx_id = min(matches, default=(SALARY_PAYOUT_WINDOW_DAYS + 1, ""))
    if distance > SALARY_PAYOUT_WINDOW_DAYS:
      continue
    found.links[tx_id] = {
      "journal_entry_id": entry["id"],
      "salary_run_id": run["id"],
      "voucher": format_voucher(entry) if entry["voucher_number"] else None,
      "entry_date": entry["entry_date"],
      "period": f"{run['period_year']}-{run['period_month']:02d}",
    }
  return found


SALARY_RUN_MISSING_HINT = """\
Ingen lönekörning betalas ut nära radens datum. Skapa och bokför lönekörningen först (gnubok_create_salary_run): den bokför bruttolön, \
skatt och arbetsgivaravgifter. Koppla sedan raden till dess verifikat."""
"""The hint on a net-salary proposal for a row no salary run is paid near (MCP, Swedish like `why`)."""


def salary_payout_link_proposal(tx: Mapping[str, Any], payout: SalaryRunPayout) -> dict[str, Any] | None:
  """The link an agent is offered for a row a booked run pays out: first in the row's list, never booked from the row,
  linked with gnubok_reconcile_match. None for a row with no cash account (the link names the bank account)."""
  if not tx.get("cash_account_id"):
    return None
  voucher = f"verifikat {payout['voucher']}" if payout["voucher"] else "dess verifikat"
  booked = f"Lönekörningen för {payout['period']} är bokförd ({voucher}, {payout['entry_date']}) och bokför redan nettolönen från banken."
  why = f"{booked} Koppla raden; bokförs den igen räknas lönen två gånger."
  return {
    "id": "salary_run_payout",
    "source": "ledger_link",
    "label": "Koppla till lönekörningens verifikat",
    "why": why,
    "confidence": 0.95,
    "books_without_review": False,
    "link_args": {
      "account_key": f"bank:{tx['cash_account_id']}",
      "pairs": [{"external_ids": [str(tx["id"])], "journal_entry_ids": [payout["journal_entry_id"]]}],
    },
  }
