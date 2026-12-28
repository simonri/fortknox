"""Cash flow scenarios as verifikat of the `books` company, and the invariant every kassaflödesanalys keeps."""

import json
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from typing import Any

from api.reports.kassaflodesanalys import generate_kassaflodesanalys
from api.reports.trial_balance import generate_trial_balance
from api.tests.reports.conftest import Books
from sqlalchemy import text

type Line = tuple[str, Any, Any]
"""(account, debit, credit)"""


def pair(debit: str, credit: str, amount: Any = 1_000) -> tuple[Line, Line]:
  return (debit, amount, 0), (credit, 0, amount)


async def open_with(books: Books, *lines: Line) -> None:
  """The balances carried in, booked in the year before: 2026 has no opening balance entry of its own."""
  if lines:
    last_year = await books.insert("fiscal_periods", name="2025", period_start="2025-01-01", period_end="2025-12-31")
    await books.verifikat("2025-06-01", *lines, fiscal_period_id=last_year)


async def cash_flow(books: Books, *entries: Sequence[Line], opening: Sequence[Line] = ()) -> dict[str, Any]:
  """The 2026 report over `entries`. None is on the year's last day: a resultatavslut there is left out by design."""
  await open_with(books, *opening)
  for entry in entries:
    await books.verifikat("2026-06-15", *entry)
  return await report(books)


async def report(books: Books, period_id: str | None = None) -> dict[str, Any]:
  return await generate_kassaflodesanalys(books.session, books.company_id, period_id or str(books.period_id))


async def post_all(books: Books, entries: Sequence[tuple[str, str, Sequence[Line]]]) -> list[str]:
  """Many posted verifikat (fiscal period, entry date, lines) in two statements, past the triggers as Books.verifikat."""
  ids = (await books.session.execute(text("SELECT gen_random_uuid()::text FROM generate_series(1, :n)"), {"n": len(entries)})).scalars().all()
  heads = [{"id": i, "period": period, "day": day, "number": number} for number, (i, (period, day, _)) in enumerate(zip(ids, entries, strict=True), 1)]
  lines = [
    {"entry": i, "account": account, "debit": str(debit), "credit": str(credit)}
    for i, (_, _, entry) in zip(ids, entries, strict=True)
    for account, debit, credit in entry
  ]
  await books.session.execute(text("SET LOCAL session_replication_role = replica"))
  await books.session.execute(
    text("""
      INSERT INTO journal_entries (id, company_id, user_id, fiscal_period_id, entry_date, status, source_type, voucher_series, voucher_number, description)
      SELECT id, :c, :u, period, day, 'posted', 'manual', 'A', number, 'Verifikat'
      FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS r(id uuid, period uuid, day date, number int)
    """),
    {"c": books.company_id, "u": books.user_id, "rows": json.dumps(heads)},
  )
  await books.session.execute(
    text("""
      INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, currency)
      SELECT entry, account, debit, credit, 'SEK'
      FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS r(entry uuid, account text, debit numeric, credit numeric)
    """),
    {"rows": json.dumps(lines)},
  )
  await books.session.execute(text("SET LOCAL session_replication_role = origin"))
  # Without statistics the reads over so many new rows are planned for a handful: seconds each.
  await books.session.execute(text("ANALYZE fiscal_periods, journal_entries, journal_entry_lines"))
  await books.session.execute(text("DELETE FROM ledger_account_days_companies WHERE company_id = :c"), {"c": books.company_id})
  return list(ids)


async def assert_balanced(books: Books) -> None:
  balance = await generate_trial_balance(books.session, books.company_id, books.period_id, closing_entry="exclude-final")
  assert balance["isBalanced"]


def assert_sections_add_up(report: Mapping[str, Any]) -> None:
  """Each section is the sum of its lines, and the three are the change in 19xx."""
  sections = [report[name] for name in ("lopande", "investerings", "finansierings")]
  for section in sections:
    assert sum((amount for name, amount in section.items() if name != "total"), Decimal(0)) == section["total"]
  assert sum(section["total"] for section in sections) == report["total_cash_flow"]
  reconciliation = report["reconciliation"]
  assert report["total_cash_flow"] == reconciliation["delta_calculated"] == reconciliation["delta_actual"]
  assert (reconciliation["mismatch_amount"], reconciliation["is_reconciled"]) == (0, True)


def prng(seed: int) -> Callable[[], float]:
  """The TS test's generator (mulberry32), so the ledgers are the ones it drew."""
  mask = 0xFFFFFFFF

  def draw() -> float:
    nonlocal seed
    seed = (seed + 0x6D2B79F5) & mask
    t = ((seed ^ (seed >> 15)) * (1 | seed)) & mask
    t = ((t + (((t ^ (t >> 7)) * (61 | t)) & mask)) & mask) ^ t
    return (t ^ (t >> 14)) / 4294967296

  return draw
