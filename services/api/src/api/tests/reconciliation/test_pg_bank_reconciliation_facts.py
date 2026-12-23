"""Port of tests/pg/bank-reconciliation-facts.pg.test.ts (20261023094100_bank_reconciliation_facts.sql and what followed
it) against api.reconciliation.bank_facts and the reads built on it:

- the bank status get_reconciliation_status builds on the facts keeps the rules the engine applied over paged rows: the
  opening-balance floor, ignored rows, posted plus reversed ledger sums, linked rows counted in the window of their
  verifikat, foreign accounts in their own currency, the bank's history;
- the facts' ledger-only lines are get_account_gl_lines_for_matching's answer, and both candidate reads answer what
  their previous SQL bodies (20261006121002) answered;
- the item listing lists the window the status counts;
- get_unexplained_bank_legs leaves out what explains a verifikat;
- every read answers the same once the company's ledger summaries are built as through the journal itself;
- no read tells a signed-in user anything about another company;
- a foreign account reconciles over an IB booked in kronor (20261123171347), and a line booked in kronor on a currency
  account counts in the currency once the account's own row books its verifikat, and only then (20261129104317).

The previous SQL bodies run live as pg_temp twins (accounted_bank_facts.sql, generated verbatim by
docs/port/tools/parity/extract_bank_facts_sql.py)."""

import json
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.common.gl_lines import get_unlinked_gl_lines
from api.reconciliation import bank_facts, candidates, db
from api.reconciliation.gl_lines import get_account_gl_lines_for_matching
from api.tests.fixtures.pg import Line, as_user, insert_posted_bank_journal_entry, insert_user, scalar
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.reconciliation.bank_books import Books, matches, open_books
from api.tests.reconciliation.rows import L, bank_lines
from api.transactions import unexplained_bank_legs
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SQL = (Path(__file__).parent / "accounted_bank_facts.sql").read_text()
YEAR = ("2026-01-01", "2026-12-31")

type Window = tuple[str | None, str | None]


@pytest_asyncio.fixture
async def accounted_sql(session: AsyncSession) -> None:
  connection = await session.connection()
  for statement in SQL.split("-- @@statement"):
    await connection.exec_driver_sql(statement)


async def set_summaries(b: Books, built: bool) -> None:
  statement = (
    "INSERT INTO ledger_account_days_companies (company_id) VALUES (:c)" if built else "DELETE FROM ledger_account_days_companies WHERE company_id = :c"
  )
  await b.session.execute(text(statement), {"c": b.company_id})


async def both_paths[T](b: Books, read: Callable[[], Awaitable[T]]) -> T:
  """Runs `read` with the company's ledger summaries built (a new company starts built) and not built (the journal),
  and expects one answer."""
  assert await scalar(b.session, "SELECT EXISTS (SELECT 1 FROM ledger_account_days_companies WHERE company_id = :c)", c=b.company_id)
  indexed = await read()
  await set_summaries(b, built=False)
  assert await read() == indexed
  await set_summaries(b, built=True)
  return indexed


async def status(b: Books, date_from: str | None = None, date_to: str | None = None, account: str = "1930", currency: str = "SEK") -> dict[str, Any]:
  return await both_paths(b, lambda: b.status(date_from, date_to, account, currency))


async def bank_in(b: Books, date_from: str, date_to: str) -> Any:
  return (await both_paths(b, lambda: b.facts(date_from, date_to)))["bank"]


def as_json(value: Any) -> Any:
  """A numeric as the number it is, everything else as JSON has it: the port's Decimals and the SQL's jsonb alike."""
  if isinstance(value, str):
    return value
  return json.loads(json.dumps(value, default=lambda v: float(v) if isinstance(v, Decimal) else str(v)), parse_int=float)


def by_line(lines: Sequence[Any]) -> list[Any]:
  return sorted((as_json(db.plain_row(line)) for line in lines), key=lambda line: line["line_id"])


async def expect_candidate_rpcs_unchanged(b: Books, from_: str | None, to: str | None) -> None:
  """Both candidate reads, now and in their previous SQL bodies, over one window: the same rows. The books have one cash
  account, so no verifikat is held on another account and linked_elsewhere (20261129103517) is false on every row."""
  low, high = (date.fromisoformat(d) if d else None for d in (from_, to))
  params = {"c": b.company_id, "low": low, "high": high}

  unlinked = [dict(line) if isinstance(line, dict) else {k: getattr(line, k) for k in line.__dataclass_fields__} for line in await _unlinked(b, low, high)]
  assert [line.pop("linked_elsewhere") for line in unlinked] == [False] * len(unlinked)
  previous = await db.rows(b.session, "SELECT * FROM pg_temp.previous_get_unlinked_gl_lines(:c, '1930', :low, :high)", params)
  assert by_line(unlinked) == by_line(previous)
  assert unlinked

  for include_matched in (False, True):
    now = await get_account_gl_lines_for_matching(b.session, b.company_id, "1930", low, high, include_matched=include_matched)
    previous = await db.rows(
      b.session,
      "SELECT * FROM pg_temp.previous_get_account_gl_lines_for_matching(:c, '1930', :low, :high, :matched)",
      {**params, "matched": include_matched},
    )
    assert by_line(now) == by_line(previous), f"include_matched={include_matched}"
    assert now


async def _unlinked(b: Books, low: date | None, high: date | None) -> list[Any]:
  return list(await get_unlinked_gl_lines(b.session, b.company_id, "1930", low, high))


async def sql_facts(b: Books, body: str, account: str, currency: str, cash: UUID | None, window: Window) -> Any:
  low, high = (date.fromisoformat(d) if d else None for d in window)
  answer = await scalar(
    b.session,
    f"SELECT pg_temp.{body}_get_bank_reconciliation_facts(:c, :account, :currency, CAST(:cash AS uuid), true, :low, :high)",
    c=b.company_id,
    account=account,
    currency=currency,
    cash=cash,
    low=low,
    high=high,
  )
  return as_json(answer if not isinstance(answer, str) else json.loads(answer))


async def expect_facts_unchanged(b: Books, windows: Sequence[Window], body: str = "previous", reads: Sequence[tuple[str, str, UUID | None]] = ()) -> None:
  """The facts now and in a previous SQL body, over each read and window, with the ledger summaries built and not: the
  same answer."""
  for built in (True, False):
    if not built:
      await set_summaries(b, built=False)
    for account, currency, cash in reads or (("1930", "SEK", b.cash), ("1930", "SEK", None)):
      for window in windows:
        now = await bank_facts.get_bank_reconciliation_facts(b.session, b.company_id, account, currency, str(cash) if cash else None, True, *window)
        assert as_json(now) == await sql_facts(b, body, account, currency, cash, window), (
          f"{'indexed' if built else 'journal'} {account} {'scoped' if cash else 'unscoped'} {window}"
        )
  await set_summaries(b, built=True)


# ── The bank status ─────────────────────────────────────────────────────────────────────────────────────────────────


def eur(amount: Decimal | int, kronor: Decimal | int | str, *, credit: bool = False) -> tuple[L, L]:
  """A pair on the EUR account 1932 stating its EUR, against 3001 in kronor."""
  return bank_lines(-Decimal(kronor) if credit else Decimal(kronor), "1932", other="3001", currency="EUR", amount_in_currency=amount)


async def eur_books_2025(session: AsyncSession) -> Books:
  """A EUR account booked in EUR through 2025 (300 in, 100 out), each row linked."""
  b = await open_books(session, ledger="1932", currency="EUR")
  deposit = await b.verifikat("2025-06-10", eur(300, 3300))
  payment = await b.verifikat("2025-09-12", eur(100, 1100, credit=True))
  await b.bank_row("2025-06-10", 300, entry=deposit, currency="EUR")
  await b.bank_row("2025-09-12", -100, entry=payment, currency="EUR")
  return b


async def kronor_opening_balance(b: Books, on: str, kronor: int) -> UUID:
  """The IB as year-end posts it: the account's kronor, no amount in EUR."""
  return await b.on_bank(on, kronor, account="1932", source_type="opening_balance")


async def eur_deposit(b: Books, on: str, amount: int) -> None:
  """`amount` in on the account, booked in EUR and linked to its bank row."""
  await b.bank_row(on, amount, entry=await b.verifikat(on, eur(amount, amount * Decimal("11.5"))), currency="EUR")


class TestGetReconciliationStatusOverTheFacts:
  async def test_floors_a_full_history_window_at_the_ib_date_so_a_prior_period_cannot_count_the_ib(self, session: AsyncSession, accounted_sql: None) -> None:
    """Issue #751."""
    b = await open_books(session)
    # The prior year's movements net to exactly the IB of the new one.
    prior = await b.on_bank("2025-03-31", 6000)
    await b.on_bank("2025-09-30", 4000)
    await b.on_bank("2026-01-01", 10000, source_type="opening_balance")
    deposit = await b.on_bank("2026-02-15", 5000)
    await b.bank_row("2025-03-31", 6000, entry=prior)
    await b.bank_row("2026-02-15", 5000, entry=deposit)

    matches(
      await status(b),
      gl_1930_balance=15000,
      gl_1930_opening_balance=10000,
      gl_1930_period_movement=5000,
      bank_transaction_total=5000,
      difference=0,
      is_reconciled=True,
    )
    # A date_from before the IB is raised to it.
    matches(await status(b, "2025-01-01"), gl_1930_opening_balance=10000, gl_1930_period_movement=5000, bank_transaction_total=5000, difference=0)
    # A window after the IB reconciles on its own movements.
    matches(
      await status(b, "2026-02-01", "2026-03-31"), gl_1930_opening_balance=0, gl_1930_period_movement=5000, bank_transaction_total=5000, difference=0
    )
    await expect_candidate_rpcs_unchanged(b, None, None)

  async def test_does_not_count_a_stornerad_opening_balance_as_the_ib_nor_floor_the_window_at_one(self, session: AsyncSession) -> None:
    b = await open_books(session)
    await b.on_bank("2026-01-01", 25000, source_type="opening_balance", reversed_after=True)
    await b.on_bank("2026-01-01", -25000, source_type="storno")
    await b.on_bank("2026-01-01", 100000, source_type="opening_balance")
    await b.bank_row("2026-01-15", 5000, entry=await b.on_bank("2026-01-15", 5000))
    # A stray stornerad IB dated mid-period must not raise the floor.
    await b.on_bank("2026-02-01", 400, source_type="opening_balance", reversed_after=True)
    await b.on_bank("2026-02-01", -400, source_type="storno")
    await b.bank_row("2026-02-10", 2000, entry=await b.on_bank("2026-02-10", 2000))

    matches(
      await status(b, "2026-01-01"),
      gl_1930_balance=107000,
      gl_1930_opening_balance=100000,
      gl_1930_period_movement=7000,
      gl_1930_correction_adjustment=-25400,
      bank_transaction_total=7000,
      difference=0,
    )

  async def test_keeps_ignored_rows_out_of_the_bank_total_and_the_match_counts_and_surfaces_them(self, session: AsyncSession) -> None:
    b = await open_books(session)
    await b.bank_row("2026-03-05", 8730, entry=await b.on_bank("2026-03-05", 8730))
    await b.bank_row("2026-03-05", 8730, ignored=True)
    await b.bank_row("2026-03-06", 500)
    # An ignored row linked through transaction_voucher_links is still not matched.
    other = await b.on_bank("2026-03-07", 700)
    await b.junction(await b.bank_row("2026-03-07", 700, ignored=True), other, 700)

    matches(
      await status(b, *YEAR),
      bank_transaction_total=9230,
      bank_transaction_count=2,
      ignored_transaction_count=2,
      ignored_transaction_total=9430,
      gl_1930_period_movement=9430,
      matched_count=1,
      unmatched_transaction_count=1,
      unmatched_transaction_total=500,
      is_reconciled=False,
    )

  async def test_sums_posted_and_reversed_lines_like_the_balance_sheet_so_a_corrected_receipt_reconciles(self, session: AsyncSession) -> None:
    b = await open_books(session)
    await b.on_bank("2026-04-10", 24000, reversed_after=True)
    await b.on_bank("2026-04-11", -24000, source_type="storno")
    correction = await b.on_bank("2026-04-11", 25000, source_type="correction")
    await b.bank_row("2026-04-10", 25000, entry=correction)
    matches(
      await status(b, *YEAR),
      gl_1930_balance=25000,
      gl_1930_correction_adjustment=1000,
      gl_1930_period_movement=25000,
      bank_transaction_total=25000,
      difference=0,
    )

    # A row that still points at the stornerad original nets the same.
    legacy = await open_books(session)
    original = await legacy.on_bank("2026-04-10", 25000)
    await legacy.bank_row("2026-04-10", 25000, entry=original)
    await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": original})
    await legacy.on_bank("2026-04-11", -25000, source_type="storno")
    await legacy.on_bank("2026-04-11", 25000, source_type="correction")
    matches(await status(legacy, *YEAR), bank_transaction_total=25000, gl_1930_period_movement=25000, difference=0)

  async def test_counts_a_linked_bank_row_in_the_window_of_its_verifikat_either_way_across_the_edge(self, session: AsyncSession, accounted_sql: None) -> None:
    b = await open_books(session)
    # A deposit dated before the window, booked inside it.
    await b.bank_row("2026-02-20", 25000, entry=await b.on_bank("2026-03-02", 25000))
    # A payment booked before the window that cleared the bank inside it.
    await b.bank_row("2026-03-02", -800, entry=await b.on_bank("2026-02-27", -800))
    await b.bank_row("2026-03-05", -5000, entry=await b.on_bank("2026-03-05", -5000))
    # Linked only through transaction_voucher_links, dated before the window.
    via_junction = await b.on_bank("2026-03-09", 300)
    await b.junction(await b.bank_row("2026-02-25", 300), via_junction, 300)

    matches(
      await status(b, "2026-03-01", "2026-12-31"),
      bank_transaction_total=20300,
      bank_transaction_count=3,
      gl_1930_period_movement=20300,
      difference=0,
      matched_count=3,
      unexplained_difference=0,
    )
    matches(await status(b, "2026-02-01", "2026-02-28"), bank_transaction_total=-800, gl_1930_period_movement=-800, difference=0)
    await expect_facts_unchanged(b, [(None, None), ("2026-02-01", "2026-02-28"), ("2026-03-01", "2026-12-31")])

  async def test_counts_a_row_linked_to_several_verifikat_on_the_latest_of_them_its_pointer_among_them(
    self, session: AsyncSession, accounted_sql: None
  ) -> None:
    b = await open_books(session)
    # Two links, the later verifikat in March: the row counts in March.
    february = await b.on_bank("2026-02-25", 300)
    march = await b.on_bank("2026-03-03", 200)
    split = await b.bank_row("2026-02-20", 500)
    await b.junction(split, february, 300)
    await b.junction(split, march, 200)
    # A pointer in March and a link in April: the later one.
    pointed = await b.on_bank("2026-03-12", 400)
    april = await b.on_bank("2026-04-02", 100)
    await b.junction(await b.bank_row("2026-03-10", 500, entry=pointed), april, 100)

    matches(await bank_in(b, "2026-02-01", "2026-02-28"), count=0, total=0)
    matches(await bank_in(b, "2026-03-01", "2026-03-31"), count=1, total=500, matched_count=1)
    matches(await bank_in(b, "2026-04-01", "2026-04-30"), count=1, total=500, matched_count=1)
    await expect_facts_unchanged(
      b,
      [
        (None, None),
        YEAR,
        ("2026-02-01", "2026-02-28"),
        ("2026-03-01", "2026-03-31"),
        ("2026-04-01", "2026-04-30"),
        ("2026-05-01", None),
        (None, "2026-03-31"),
      ],
    )

  async def test_counts_a_row_whose_link_books_nothing_as_open_on_its_own_date(self, session: AsyncSession) -> None:
    b = await open_books(session)
    # A clearing link books no bank amount, wherever its verifikat sits.
    elsewhere = await b.on_bank("2026-04-20", 50, account="1910")
    await b.junction(await b.bank_row("2026-03-15", 50), elsewhere, 50, role="clearing")
    # A stornerad verifikat books nothing.
    reversed_ = await b.on_bank("2026-05-05", 70, reversed_after=True)
    await b.junction(await b.bank_row("2026-04-28", 70), reversed_, 70)

    matches(await bank_in(b, "2026-03-01", "2026-03-31"), count=1, total=50, matched_count=0, unmatched_count=1)
    matches(await bank_in(b, "2026-04-01", "2026-04-30"), count=1, total=70, matched_count=0, unmatched_count=1)
    matches(await bank_in(b, "2026-05-01", "2026-05-31"), count=0, total=0)

  async def test_still_drops_an_unlinked_row_dated_before_the_opening_balance_floor(self, session: AsyncSession) -> None:
    b = await open_books(session)
    await b.on_bank("2026-01-01", 1000, source_type="opening_balance")
    await b.bank_row("2025-12-17", 25000, entry=await b.on_bank("2026-01-05", 25000))
    await b.bank_row("2025-12-10", 999)

    matches(
      await status(b),
      gl_1930_opening_balance=1000,
      bank_transaction_total=25000,
      bank_transaction_count=1,
      unmatched_transaction_count=0,
      difference=0,
    )

  async def test_splits_the_difference_into_the_work_lists_the_open_remainder_of_a_partial_slice_included(
    self, session: AsyncSession, accounted_sql: None
  ) -> None:
    b = await open_books(session)
    await b.bank_row("2026-03-01", 1000, entry=await b.on_bank("2026-03-01", 1000))
    await b.bank_row("2026-03-02", 500)
    await b.on_bank("2026-03-03", -300)
    # One payment of -500 over two verifikat: 100 of the first's 300 and all of the second's 400.
    part = await b.on_bank("2026-08-05", -300)
    full = await b.on_bank("2026-08-05", -400)
    await b.on_bank("2026-08-05", 200)
    split = await b.bank_row("2026-08-05", -500)
    await b.junction(split, part, -100)
    await b.junction(split, full, -400)

    matches(
      await status(b, *YEAR),
      bank_transaction_total=1000,
      gl_1930_period_movement=200,
      difference=800,
      unmatched_transaction_total=500,
      # -300 open on its own, -200 left of the partial slice, +200 the credit.
      unmatched_gl_line_count=3,
      unmatched_gl_line_total=-300,
      unexplained_difference=0,
      is_reconciled=False,
    )
    await expect_candidate_rpcs_unchanged(b, *YEAR)

    facts = await b.facts(*YEAR)
    async with as_user(session, b.reader):
      listed = await get_account_gl_lines_for_matching(session, b.company_id, "1930", facts["effective_from"], "2026-12-31")
    assert by_line(facts["candidates"]) == by_line(listed)
    assert len(facts["candidates"]) == 3

  async def test_reconciles_a_eur_account_in_eur_and_says_when_its_lines_cannot_be_expressed_in_it(self, session: AsyncSession) -> None:
    b = await open_books(session, ledger="1932", currency="EUR")
    await b.bank_row("2026-03-05", 100, entry=await b.verifikat("2026-03-05", eur(100, 1150)), currency="EUR")
    matches(
      await status(b, *YEAR, "1932", "EUR"),
      currency="EUR",
      gl_1930_period_movement=100,
      bank_transaction_total=100,
      difference=0,
      is_reconciled=True,
      not_reconcilable_reason=None,
    )

    # A line with only a SEK figure on the EUR account: nothing to convert with.
    await b.on_bank("2026-03-06", 1150, account="1932")
    matches(
      await status(b, *YEAR, "1932", "EUR"),
      unconvertible_gl_line_count=1,
      not_reconcilable_reason="gl_lines_missing_currency_amount",
      unmatched_gl_line_total=None,
      is_reconciled=False,
    )

  async def test_reads_a_sek_account_on_its_sek_figures_when_its_lines_carry_a_foreign_label(self, session: AsyncSession) -> None:
    b = await open_books(session)
    paid = await b.verifikat("2026-03-05", bank_lines(-1150, other="2440", currency="EUR", amount_in_currency=100))
    await b.bank_row("2026-03-05", -1150, entry=paid)
    matches(await status(b, *YEAR), gl_1930_period_movement=-1150, difference=0, unconvertible_gl_line_count=0, is_reconciled=True)

  # 20261123171347: year-end, SIE import and set_opening_balances post the IB in kronor, so its line on a foreign account
  # carries no amount in the account's currency. The comparison is over the movement after the IB and never used that
  # line; the IB's own amount is what stood the day before.

  async def test_reconciles_a_eur_account_over_a_year_start_whose_ib_is_booked_in_kronor(self, session: AsyncSession) -> None:
    b = await eur_books_2025(session)
    await kronor_opening_balance(b, "2026-01-01", 2200)
    await eur_deposit(b, "2026-03-05", 100)

    matches(
      await status(b, *YEAR, "1932", "EUR"),
      currency="EUR",
      # What stood on the account on 2025-12-31, by the lines that say EUR.
      gl_1930_opening_balance=200,
      gl_1930_balance=300,
      gl_1930_period_movement=100,
      bank_transaction_total=100,
      difference=0,
      unconvertible_gl_line_count=0,
      not_reconcilable_reason=None,
      is_reconciled=True,
    )
    assert await b.currency_balance("2026-06-30") == 300

  async def test_reads_through_every_kronor_ib_back_to_the_lines_that_say_the_currency(self, session: AsyncSession) -> None:
    b = await eur_books_2025(session)
    await kronor_opening_balance(b, "2026-01-01", 2200)
    await eur_deposit(b, "2026-03-05", 100)
    await kronor_opening_balance(b, "2027-01-01", 3350)
    await eur_deposit(b, "2027-02-01", 40)

    matches(
      await status(b, "2027-01-01", "2027-12-31", "1932", "EUR"),
      gl_1930_opening_balance=300,
      gl_1930_balance=340,
      gl_1930_period_movement=40,
      difference=0,
      not_reconcilable_reason=None,
      is_reconciled=True,
    )

  async def test_takes_an_ib_that_states_its_amount_in_the_currency_as_booked(self, session: AsyncSession) -> None:
    b = await eur_books_2025(session)
    await b.verifikat("2026-01-01", eur(250, 2900), source_type="opening_balance")
    await eur_deposit(b, "2026-03-05", 100)

    matches(
      await status(b, *YEAR, "1932", "EUR"), gl_1930_opening_balance=250, gl_1930_balance=350, gl_1930_period_movement=100, is_reconciled=True
    )
    assert await b.currency_balance("2026-06-30") == 350

  async def test_compares_the_movement_and_reports_no_balance_when_the_lines_before_the_ib_carry_no_currency(self, session: AsyncSession) -> None:
    b = await open_books(session, ledger="1932", currency="EUR")
    # History that came in kronor only, as an SIE file gives it.
    await b.on_bank("2025-06-10", 3300, account="1932")
    await kronor_opening_balance(b, "2026-01-01", 3300)
    await eur_deposit(b, "2026-03-05", 100)

    matches(
      await status(b, *YEAR, "1932", "EUR"),
      gl_1930_opening_balance=None,
      gl_1930_balance=None,
      gl_1930_period_movement=100,
      bank_transaction_total=100,
      difference=0,
      unconvertible_gl_line_count=0,
      not_reconcilable_reason=None,
      is_reconciled=True,
    )
    assert await b.currency_balance("2026-06-30") is None
    # The year that holds the kronor-only line itself still cannot be compared.
    matches(
      await status(b, "2025-01-01", "2025-12-31", "1932", "EUR"),
      unconvertible_gl_line_count=1,
      not_reconcilable_reason="gl_lines_missing_currency_amount",
      is_reconciled=False,
    )

  async def test_reports_no_balance_for_an_ib_that_brings_in_what_the_ledger_never_held(self, session: AsyncSession) -> None:
    # An import's first year, or set_opening_balances: the IB is the first thing on the account, so nothing says what it
    # is in EUR. Not 0.
    first = await open_books(session, ledger="1932", currency="EUR")
    await kronor_opening_balance(first, "2026-01-01", 3300)
    await eur_deposit(first, "2026-03-05", 100)
    matches(
      await status(first, *YEAR, "1932", "EUR"),
      gl_1930_opening_balance=None,
      gl_1930_balance=None,
      gl_1930_period_movement=100,
      difference=0,
      not_reconcilable_reason=None,
      is_reconciled=True,
    )
    assert await first.currency_balance("2026-06-30") is None

    # Nor an IB that states other kronor than the lines before it hold (2 200 kr, 200 EUR): it does not restate them.
    other = await eur_books_2025(session)
    await kronor_opening_balance(other, "2026-01-01", 5000)
    matches(await status(other, *YEAR, "1932", "EUR"), gl_1930_opening_balance=None, gl_1930_balance=None, not_reconcilable_reason=None)
    assert await other.currency_balance("2026-06-30") is None
    assert await other.currency_balance("2025-12-31") == 200

  async def test_still_counts_a_kronor_only_line_after_the_ib_as_one_the_comparison_lacks(self, session: AsyncSession) -> None:
    b = await eur_books_2025(session)
    await kronor_opening_balance(b, "2026-01-01", 2200)
    await b.on_bank("2026-03-06", 1150, account="1932")

    matches(
      await status(b, *YEAR, "1932", "EUR"),
      gl_1930_opening_balance=200,
      unconvertible_gl_line_count=1,
      not_reconcilable_reason="gl_lines_missing_currency_amount",
      is_reconciled=False,
    )
    assert await b.currency_balance("2026-06-30") is None

  async def test_answers_a_sek_account_its_balance_in_kronor_floored_at_the_ib(self, session: AsyncSession) -> None:
    b = await open_books(session)
    await b.on_bank("2025-05-01", 700)
    await b.on_bank("2026-01-01", 700, source_type="opening_balance")
    await b.on_bank("2026-02-01", -200)
    assert await b.currency_balance("2026-12-31", "1930", "SEK") == 500

  async def test_starts_the_comparison_at_the_bank_history_and_compares_the_saldo_there(self, session: AsyncSession) -> None:
    """crm#1221."""
    b = await open_books(session)
    await b.on_bank("2026-01-01", 10000, source_type="opening_balance")
    await b.on_bank("2026-03-10", 5000, source_type="import")
    await b.on_bank("2026-05-20", -2000, source_type="import")
    for on, amount in (("2026-07-20", 1000), ("2026-08-05", -300), ("2026-10-02", 50)):
      await b.bank_row(on, amount, entry=await b.on_bank(on, amount))
    await session.execute(
      text("UPDATE cash_accounts SET balance = 13750, balance_updated_at = :at WHERE id = :id"), {"at": datetime(2026, 10, 15, 5, tzinfo=UTC), "id": b.cash}
    )

    matches(
      await status(b),
      history_start="2026-07-20",
      before_history_count=2,
      before_history_total=3000,
      gl_1930_period_movement=750,
      bank_transaction_total=750,
      difference=0,
      ledger_balance_before_start=13000,
      saldo_at_start=13000,
      opening_difference=0,
    )
    # A window ending before the balance day still reads the rows up to it.
    matches(await status(b, None, "2026-09-30"), gl_1930_period_movement=700, bank_transaction_total=700, saldo_at_start=13000, difference=0)

  async def test_tells_an_unscoped_read_how_many_cash_accounts_its_rows_spread_over(self, session: AsyncSession) -> None:
    b = await open_books(session)
    savings = await b.cash_account("1931")
    await b.bank_row("2026-03-01", 100)
    await b.bank_row("2026-03-02", 200, cash=savings)
    assert (await b.facts(*YEAR, scoped=False))["read_window_cash_accounts"] == 2
    assert (await b.facts(*YEAR))["read_window_cash_accounts"] is None

  async def test_answers_nothing_about_a_company_to_a_user_who_is_not_a_member(
    self, session: AsyncSession, accounted_sql: None, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    b = await open_books(session)
    await b.bank_row("2026-03-01", 100, entry=await b.on_bank("2026-03-01", 100))
    await b.on_bank("2026-03-02", -40)
    outsider = b.read_by(await insert_user(session))

    facts = await outsider.facts(*YEAR)
    matches(facts["gl"], balance=0)
    matches(facts["bank"], count=0, total=0, history_start=None)
    assert facts["candidates"] == []

    async def entry_counts(reader: Books) -> tuple[int, int]:
      async with as_user(session, reader.reader):
        unlinked = await candidates.bank_account_unlinked_entries(session, b.company_id, "1930", None, None)
        every = await candidates.bank_account_candidate_entries(session, b.company_id, "1930", None, None, True)
      return len(unlinked), len(every)

    assert await entry_counts(b) == (1, 2)
    assert await entry_counts(outsider) == (0, 0)

    fake_if_stubbed(monkeypatch, unexplained_bank_legs, "get_unexplained_bank_legs", accounted_unexplained_bank_legs)
    async with as_user(session, outsider.reader):
      assert await unexplained_bank_legs.get_unexplained_bank_legs(session, b.company_id, "1930", date(2026, 1, 1), date(2026, 12, 31), []) == []

    assert await b.currency_balance("2026-12-31", "1930", "SEK") == 60
    assert await outsider.currency_balance("2026-12-31", "1930", "SEK") == 0
    await b.on_bank("2027-01-01", 60, source_type="opening_balance")
    assert await b.ib_in_currency("2027-01-01") == 60
    assert await outsider.ib_in_currency("2027-01-01") == 0


# ── A kronor line on a currency account, read through the row that books it ─────────────────────────────────────────

TRANSFER = (Line("1930", debit_amount=47250), Line("1982", credit_amount=47250))


async def booked_from_its_row(b: Books, sek_row: UUID, lines: Sequence[Line]) -> UUID:
  """The verifikat the engine posts from the SEK row, the row pointing at it."""
  entry = await insert_posted_bank_journal_entry(
    b.session, b.s, transaction_id=sek_row, voucher_number=next(b.numbers), lines=lines, entry_date=date(2026, 11, 12)
  )
  await b.session.execute(text("UPDATE transactions SET journal_entry_id = :je WHERE id = :t"), {"je": entry, "t": sek_row})
  return entry


async def transfer(session: AsyncSession, lines: Sequence[Line] = TRANSFER, sek_amount: Decimal | int = 47250) -> tuple[Books, Books, UUID]:
  """The shape production holds (2026-11): a SEK deposit booked from its row by category onto 1982, the USD account. The
  engine stamps a foreign row's own bank line only, so both lines carry kronor and no amount in USD. Answers the books
  seen from the SEK account, from the USD account, and the verifikat."""
  b = await open_books(session)
  usd = b.on(await b.cash_account("1982", "USD"))
  return b, usd, await booked_from_its_row(b, await b.bank_row("2026-11-12", sek_amount), lines)


async def usd_row(usd: Books, amount: int, entry: UUID | None = None, *, kronor: Decimal | str | None = "at 9.60", ignored: bool = False) -> UUID:
  """A USD row on the USD account, booked by `entry` through its pointer, with the kronor its feed gave it."""
  row = await usd.bank_row("2026-11-12", amount, currency="USD", entry=entry, ignored=ignored)
  stated = amount * Decimal("9.60") if kronor == "at 9.60" else kronor
  await usd.session.execute(text("UPDATE transactions SET amount_sek = :k WHERE id = :t"), {"k": stated, "t": row})
  return row


async def usd_status(usd: Books) -> dict[str, Any]:
  return await status(usd, *YEAR, "1982", "USD")


async def read_through(usd: Books, *, scoped: bool = True) -> list[Decimal]:
  """account_line_amounts_from_bank_rows on the USD account, as the books' reader."""
  async with as_user(usd.session, usd.reader):
    company, _ = await bank_facts.readable_company(usd.session, usd.company_id)
    rows = await db.rows(
      usd.session,
      bank_facts._LINE_AMOUNTS_FROM_BANK_ROWS,
      {
        "company_id": company,
        "account_number": "1982",
        "currency": "USD",
        "cash_account_id": str(usd.cash) if scoped else None,
        "include_unassigned": False,
      },
    )
  return [row["amount"] for row in rows]


class TestALineBookedInKronorOnACurrencyAccountReadThroughTheBankRowThatBooksIt:
  async def test_counts_the_line_in_usd_once_the_usd_row_is_linked_to_the_verifikat_and_reconciles_the_account(self, session: AsyncSession) -> None:
    b, usd, entry = await transfer(session)
    # Before the USD row is linked nothing says what the line is in USD.
    matches(
      await usd_status(usd), unconvertible_gl_line_count=1, not_reconcilable_reason="gl_lines_missing_currency_amount", is_reconciled=False
    )
    assert await b.currency_balance("2026-12-31", "1982", "USD") is None

    await usd_row(usd, -5000, entry)
    matches(
      await usd_status(usd),
      currency="USD",
      gl_1930_period_movement=-5000,
      bank_transaction_total=-5000,
      difference=0,
      matched_count=1,
      unmatched_transaction_count=0,
      unconvertible_gl_line_count=0,
      not_reconcilable_reason=None,
      is_reconciled=True,
    )
    assert await b.currency_balance("2026-12-31", "1982", "USD") == -5000
    # The next year's IB in kronor restates the ledger, so it reads through too.
    await b.on_bank("2027-01-01", -47250, account="1982", source_type="opening_balance")
    matches(await status(usd, "2027-01-01", "2027-12-31", "1982", "USD"), gl_1930_opening_balance=-5000, gl_1930_balance=-5000)
    # The SEK account is read as before: kronor, the SEK row matched.
    matches(await status(b, *YEAR), gl_1930_period_movement=47250, bank_transaction_total=47250, difference=0, is_reconciled=True)

  async def test_reads_an_unassigned_row_on_the_primary_account_in_the_status_and_the_balance_alike(self, session: AsyncSession) -> None:
    # The USD account is the primary one, so it claims the rows that have no cash account: the status reads the row, and
    # so does the balance.
    b = await open_books(session, ledger="1982", currency="USD")
    sek = await b.cash_account("1930")
    entry = await booked_from_its_row(b, await b.bank_row("2026-11-12", 47250, cash=sek), TRANSFER)
    row = await b.bank_row("2026-11-12", -5000, currency="USD", entry=entry, assigned=False)
    await session.execute(text("UPDATE transactions SET amount_sek = -48000 WHERE id = :t"), {"t": row})

    matches(
      await usd_status(b), gl_1930_period_movement=-5000, bank_transaction_total=-5000, unconvertible_gl_line_count=0, is_reconciled=True
    )
    assert await b.currency_balance("2026-12-31", "1982", "USD") == -5000

  async def test_reads_the_row_through_a_bank_line_link_as_through_its_pointer(self, session: AsyncSession) -> None:
    _, usd, entry = await transfer(session)
    await usd.junction(await usd_row(usd, -5000), entry, -5000)
    matches(await usd_status(usd), gl_1930_period_movement=-5000, unconvertible_gl_line_count=0, is_reconciled=True)

  async def test_reads_a_typed_transfer_whose_kursdifferens_is_booked_beside_it(self, session: AsyncSession) -> None:
    _, usd, entry = await transfer(
      session, (Line("1930", debit_amount="238.4"), Line("1982", credit_amount=250), Line("7960", debit_amount="11.6")), Decimal("238.4")
    )
    await usd_row(usd, -25, entry, kronor=Decimal("-248.75"))
    matches(await usd_status(usd), gl_1930_period_movement=-25, unconvertible_gl_line_count=0, is_reconciled=True)

  async def test_leaves_the_line_unconvertible_when_no_single_row_of_the_account_is_its_movement(self, session: AsyncSession) -> None:
    # Two rows on the side the line books.
    _, two, entry = await transfer(session)
    await usd_row(two, -2500, entry)
    await usd_row(two, -2500, entry)
    assert await read_through(two) == []
    matches(await usd_status(two), unconvertible_gl_line_count=1, is_reconciled=False)

    # A row that another verifikat books as well: its share of each is not known in USD.
    _, shared, entry = await transfer(session)
    row = await usd_row(shared, -5000, entry)
    await shared.junction(row, await shared.verifikat("2026-11-13", bank_lines(-100, "1982", other="6570")), -10)
    assert await read_through(shared) == []

    # Two lines on the account on that side.
    _, split, entry = await transfer(session, (Line("1930", debit_amount=47250), Line("1982", credit_amount=40000), Line("1982", credit_amount=7250)))
    await usd_row(split, -5000, entry)
    matches(await usd_status(split), unconvertible_gl_line_count=2, is_reconciled=False)

    # A row whose kronor are not this line's at another rate (a part of it), and a row with no kronor at all, which
    # cannot be measured against it.
    _, part, entry = await transfer(session)
    await usd_row(part, -2000, entry, kronor=Decimal(-19200))
    matches(await usd_status(part), unconvertible_gl_line_count=1, is_reconciled=False)
    _, unmeasured, entry = await transfer(session)
    await usd_row(unmeasured, -50, entry, kronor=None)
    assert await read_through(unmeasured) == []

    # A line that names another currency.
    _, named, entry = await transfer(session, (Line("1930", debit_amount=47250), Line("1982", credit_amount=47250, currency="EUR")))
    await usd_row(named, -5000, entry)
    assert await read_through(named) == []

    # The USD row ignored instead of linked (an ignored row carries no verifikat): nothing says what the line is in USD,
    # and the bank side leaves the row out.
    _, ignored, _ = await transfer(session)
    await usd_row(ignored, -5000, ignored=True)
    assert await read_through(ignored) == []
    matches(await usd_status(ignored), unconvertible_gl_line_count=1, ignored_transaction_count=1, bank_transaction_total=0, is_reconciled=False)

  async def test_reads_no_row_for_a_reversed_verifikat_the_storno_leaves_its_row_open(self, session: AsyncSession) -> None:
    b = await open_books(session)
    usd = b.on(await b.cash_account("1982", "USD"))
    entry = await b.verifikat("2026-11-12", bank_lines(47250, other="1982"), reversed_after=True)
    await usd.bank_row("2026-11-12", -5000, currency="USD", entry=entry)
    matches(await usd_status(usd), unconvertible_gl_line_count=1, unmatched_transaction_count=1, is_reconciled=False)

  async def test_answers_a_sek_account_and_a_usd_account_no_row_reads_through_as_20261123171347_did(
    self, session: AsyncSession, accounted_sql: None
  ) -> None:
    b, usd, _ = await transfer(session)
    await usd_row(usd, -5000)
    await b.verifikat("2026-11-24", bank_lines(-960, "1982", other="6570", currency="USD", amount_in_currency=100))

    reads = (("1930", "SEK", b.cash), ("1930", "SEK", None), ("1982", "USD", usd.cash))
    await expect_facts_unchanged(b, [YEAR], body="before", reads=reads)
    for account, currency in (("1930", "SEK"), ("1982", "USD")):
      before = await scalar(
        session, "SELECT pg_temp.before_account_currency_balance(:c, :a, :cur, DATE '2026-12-31')", c=b.company_id, a=account, cur=currency
      )
      assert await b.currency_balance("2026-12-31", account, currency) == before

  async def test_tells_a_user_who_is_not_a_member_nothing(self, session: AsyncSession) -> None:
    _, usd, entry = await transfer(session)
    await usd_row(usd, -5000, entry)
    assert await read_through(usd) == [-5000]
    assert await read_through(usd, scoped=False) == [-5000]
    assert await read_through(usd.read_by(await insert_user(session))) == []


# ── The bank rows of one account ────────────────────────────────────────────────────────────────────────────────────


async def items(b: Books, **options: Any) -> dict[str, Any]:
  return await both_paths(b, lambda: b.items(**{"today": "2026-12-31", **options}))


class TestListAccountItemsOverTheItemsRead:
  async def test_buckets_the_window_as_the_status_counts_it_and_pages_the_matched_rows_from_the_read(self, session: AsyncSession) -> None:
    b = await open_books(session)
    booked_row = await b.bank_row("2026-03-03", -31200, entry=await b.on_bank("2026-03-03", -31200))
    inside = await b.on_bank("2026-03-02", 25000)
    pulled_in = await b.bank_row("2026-02-20", 25000, entry=inside)
    pushed_out = await b.bank_row("2026-03-02", -800, entry=await b.on_bank("2026-02-27", -800))
    ignored = await b.bank_row("2026-03-04", -10, ignored=True)
    opened = await b.bank_row("2026-03-05", -1046)
    split_a = await b.on_bank("2026-03-06", -200)
    split_b = await b.on_bank("2026-03-06", -300)
    split = await b.bank_row("2026-03-06", -500)
    await b.junction(split, split_a, -200)
    await b.junction(split, split_b, -300)
    lonely = await b.on_bank("2026-03-07", -45)

    window = {"window_from": "2026-03-01", "window_to": "2026-12-31"}
    every = await items(b, **window, limit=200)
    ids = [i["item_id"] for i in every["items"]]
    assert {
      (str(opened), "unmatched_external"),
      (str(lonely), "unmatched_ledger"),
      (str(ignored), "ignored"),
      (str(booked_row), "matched"),
      (str(pulled_in), "matched"),
      (str(split), "matched"),
    } <= {(i["item_id"], i["bucket"]) for i in every["items"]}
    # The payment booked before the window is counted there, not here.
    assert str(pushed_out) not in ids
    assert every["total_count"] == len(ids)
    (moved,) = (i for i in every["items"] if i["item_id"] == str(pulled_in))
    assert (moved["linked_journal_entry_id"], moved["linked_entry"]["entry_date"]) == (str(inside), "2026-03-02")

    # Paging reads the same rows, in the same order.
    page = await items(b, **window, limit=2, offset=3)
    assert [i["item_id"] for i in page["items"]] == ids[3:5]
    matches(page, total_count=every["total_count"], has_more=every["total_count"] > 5)
    matched = [i["item_id"] for i in every["items"] if i["bucket"] == "matched"]
    matched_page = await items(b, **window, bucket="matched", limit=1, offset=1)
    assert [i["item_id"] for i in matched_page["items"]] == matched[1:2]
    matches(matched_page, total_count=len(matched), has_more=True, next_offset=2)

  async def test_lists_the_verifikat_from_before_the_bank_history_on_their_own(self, session: AsyncSession) -> None:
    b = await open_books(session)
    imported = await b.on_bank("2026-03-10", 5000, source_type="import")
    year_start = await b.on_bank("2026-01-01", 10000)
    await b.bank_row("2026-07-20", 1000, entry=await b.on_bank("2026-07-20", 1000))

    before = await items(b, bucket="before_history", window_from=YEAR[0], window_to=YEAR[1])
    assert {i["item_id"]: i["ib_eligible"] for i in before["items"]} == {str(imported): False, str(year_start): True}
    assert len(before["items"]) == 2
    assert before["before_history"] == {"count": 2, "total": 15000, "history_start": "2026-07-20"}


# ── The covering-set legs ───────────────────────────────────────────────────────────────────────────────────────────


async def accounted_unexplained_bank_legs(
  session: AsyncSession, company_id: UUID | str, account_number: str | None, low: date, high: date, own_transaction_ids: Sequence[UUID | str]
) -> list[dict[str, Any]]:
  """Accounted's own body, while banking's port is a stub, behind the membership RLS its tables had."""
  company, _ = await bank_facts.readable_company(session, company_id)
  return await db.rows(
    session,
    "SELECT * FROM pg_temp.get_unexplained_bank_legs(CAST(:c AS uuid), :account, :low, :high, CAST(:own AS uuid[]))",
    {"c": company, "account": account_number, "low": low, "high": high, "own": [str(i) for i in own_transaction_ids]},
  )


class TestGetUnexplainedBankLegs:
  async def test_leaves_out_scaffolding_and_every_verifikat_something_else_already_explains(
    self, session: AsyncSession, accounted_sql: None, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    fake_if_stubbed(monkeypatch, unexplained_bank_legs, "get_unexplained_bank_legs", accounted_unexplained_bank_legs)
    b = await open_books(session)
    opened = await b.on_bank("2026-07-10", 62500)
    await b.bank_row("2026-07-11", 25750, entry=await b.on_bank("2026-07-11", 25750))
    own = await b.on_bank("2026-07-12", 100)
    own_row = await b.bank_row("2026-07-12", 100, entry=own)
    linked = await b.on_bank("2026-07-13", 300)
    await b.junction(await b.bank_row("2026-07-13", 300), linked, 300)
    await b.on_bank("2026-07-14", -500, source_type="storno")
    await b.on_bank("2026-07-14", 500, source_type="correction")
    await b.on_bank("2026-07-01", 900, source_type="opening_balance")
    await b.on_bank("2026-08-01", 10)
    moved = await b.verifikat("2026-07-15", bank_lines(-40, other="1940"))

    async def legs(account: str | None, own_ids: Sequence[UUID] = ()) -> list[tuple[str, str]]:
      async def read() -> list[tuple[str, str]]:
        async with as_user(session, b.reader):
          rows = await unexplained_bank_legs.get_unexplained_bank_legs(session, b.company_id, account, date(2026, 7, 1), date(2026, 7, 31), own_ids)
        return sorted((str(row["journal_entry_id"]), row["account_number"]) for row in rows)

      return await both_paths(b, read)

    # The searched row's own pointer does not explain its verifikat.
    assert await legs("1930", [own_row]) == sorted([(str(opened), "1930"), (str(own), "1930"), (str(moved), "1930")])
    # Without an account the bank range 1910-1949 is read, on the journal.
    assert await legs(None) == sorted([(str(opened), "1930"), (str(moved), "1930"), (str(moved), "1940")])
