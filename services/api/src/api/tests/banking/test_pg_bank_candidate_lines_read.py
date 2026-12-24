"""Port of tests/pg/bank-candidate-lines-read.pg.test.ts (3). The candidate lists of bank reconciliation, read the way the
matcher reads them (fetch_unlinked_gl_lines, fetch_gl_lines_for_matching), answer exactly what their RPCs' ports answer,
and judge each verifikat once (crm#2150).

get_unlinked_gl_lines and get_account_gl_lines_for_matching run over the whole window; on the largest company's account a
single run took longer than the statement timeout. The reads ask each RPC's narrowing once and its predicate on slices of
the verifikat it names. The oracle is the whole RPC, sorted here in its order: a change to an RPC's port that its two
halves do not carry fails.

Accounted's second page of the slice that holds more than 1 000 lines was PostgREST's row cap, which Fortknox has not: each
slice is asked once."""

import re
from dataclasses import asdict, dataclass
from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.common.gl_lines import get_unlinked_gl_lines
from api.reconciliation import candidates, db
from api.reconciliation.bank_reconciliation import fetch_gl_lines_for_matching, fetch_unlinked_gl_lines
from api.reconciliation.gl_lines import get_account_gl_lines_for_matching
from api.tests.banking.ingest_world import statements
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  as_user,
  commit_checks,
  insert_cash_account,
  insert_company,
  insert_company_member,
  insert_fiscal_period,
  insert_posted_journal_entry,
  insert_transaction,
  insert_user,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

type Rows = list[dict[str, Any]]


@dataclass(frozen=True, slots=True)
class Books:
  session: AsyncSession
  user_id: UUID
  company_id: UUID
  periods: dict[int, UUID]
  cash1930: UUID
  cash1940: UUID

  async def bulk_verifikat(self, account: str, count: int) -> None:
    """`count` verifikat of two lines each, posted the way the fixtures post one (draft, lines, posted), in one statement
    each: on `account` against 3001, spread over both years, and every third paid out. Every tenth is in series B with the
    day and the number of the series A verifikat before it, so between those two the order falls to line_id."""
    params = {"u": self.user_id, "c": self.company_id, "fp2025": self.periods[2025], "fp2026": self.periods[2026], "account": account}
    for statement in (
      f"""CREATE TEMP TABLE plan ON COMMIT DROP AS
          SELECT gen_random_uuid() AS id, g,
                 (date '2025-01-01' + ((g * 37) % 700)) AS d,
                 text 'A' AS series, 0 AS voucher,
                 CAST(100 + (g % 250) AS numeric) + 0.25 AS amount,
                 g % 3 = 0 AS out
          FROM generate_series(1, {count}) g""",
      """UPDATE plan p SET voucher = n.v
         FROM (SELECT g, CAST(row_number() OVER (PARTITION BY extract(year FROM d) ORDER BY d, g) AS int) AS v
               FROM plan WHERE g % 10 <> 0) n
         WHERE p.g = n.g""",
      "UPDATE plan p SET series = 'B', d = a.d, voucher = a.voucher FROM plan a WHERE p.g % 10 = 0 AND a.g = p.g - 1",
    ):
      await self.session.execute(text(statement))
    await self.session.execute(
      text("""INSERT INTO journal_entries
                (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, source_type, status)
              SELECT p.id, :u, :c, CASE WHEN p.d < '2026-01-01' THEN CAST(:fp2025 AS uuid) ELSE CAST(:fp2026 AS uuid) END,
                     p.voucher, p.series, p.d, 'Betalning ' || p.g, 'manual', 'draft'
              FROM plan p"""),
      params,
    )
    await self.session.execute(
      text("""INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, currency, sort_order)
              SELECT p.id, CAST(:account AS text), CASE WHEN p.out THEN 0 ELSE p.amount END, CASE WHEN p.out THEN p.amount ELSE 0 END, 'SEK', 0 FROM plan p
              UNION ALL
              SELECT p.id, '3001', CASE WHEN p.out THEN p.amount ELSE 0 END, CASE WHEN p.out THEN 0 ELSE p.amount END, 'SEK', 1 FROM plan p"""),
      params,
    )
    await self.session.execute(text("UPDATE journal_entries SET status = 'posted' WHERE company_id = :c AND status = 'draft'"), params)
    await commit_checks(self.session)

  async def verifikat(self, day: str, *lines: Line, source_type: str = "manual", reverses: UUID | None = None) -> UUID:
    """One verifikat with every line it is given; `reverses` makes it the storno of that one."""
    entry_date = date.fromisoformat(day)
    entry_id = await insert_posted_journal_entry(
      self.session,
      Seeded(self.user_id, self.company_id, self.periods[entry_date.year]),
      voucher_number=0,
      lines=lines,
      entry_date=entry_date,
      description=f"Verifikat {day}",
      source_type=source_type,
      reverses_id=reverses,
    )
    if reverses:
      await self.session.execute(text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = :o"), {"s": entry_id, "o": reverses})
    return entry_id

  async def bank_row(self, cash: UUID, day: str, amount: int, entry_id: UUID | None = None) -> UUID:
    """A bank row on a cash account, optionally booking a verifikat."""
    return await insert_transaction(
      self.session, self.company_id, self.user_id, transaction_date=date.fromisoformat(day), amount=amount, cash_account_id=cash, journal_entry_id=entry_id
    )

  async def slice(self, entry_id: UUID, day: str, amount: int) -> None:
    """A bank row that pays `amount` of a verifikat through transaction_voucher_links (the 1:N door)."""
    row = await self.bank_row(self.cash1930, day, amount)
    await self.session.execute(
      text("""INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
              VALUES (:u, :c, :t, :e, :a, 'bank_line')"""),
      {"u": self.user_id, "c": self.company_id, "t": row, "e": entry_id, "a": amount},
    )


async def new_books(session: AsyncSession) -> Books:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  await insert_company_member(session, company_id, user_id, "owner")
  periods = {
    year: await insert_fiscal_period(session, user_id, company_id, period_start=date(year, 1, 1), period_end=date(year, 12, 31), name=str(year))
    for year in (2025, 2026)
  }
  cash1930 = await insert_cash_account(session, company_id, "1930", is_primary=True)
  return Books(session, user_id, company_id, periods, cash1930, await insert_cash_account(session, company_id, "1940"))


async def seed(session: AsyncSession) -> Books:
  """The books every case reads: 1 150 ordinary verifikat on 1930 (three slices), one verifikat with 1 100 lines on it, and
  the shapes the predicates judge."""
  b = await new_books(session)
  await b.bulk_verifikat("1930", 1150)
  await b.verifikat("2026-04-30", *(Line("1930", debit_amount=1) for _ in range(1100)), Line("3001", credit_amount=1100))
  # An ingående balans, never a candidate, and one so labelled mid-year, an ordinary verifikat.
  await b.verifikat("2026-01-01", Line("1930", debit_amount=5000), Line("2099", credit_amount=5000), source_type="opening_balance")
  await b.verifikat("2026-02-10", Line("1930", credit_amount=300), Line("6570", debit_amount=300), source_type="opening_balance")
  # A storno pair: neither the stornerad original nor its storno.
  original = await b.verifikat("2026-03-01", Line("1930", credit_amount=450), Line("6110", debit_amount=450))
  await b.verifikat("2026-03-02", Line("1930", debit_amount=450), Line("6110", credit_amount=450), source_type="storno", reverses=original)
  # A verifikat a bank row books: out of the unlinked list.
  booked = await b.verifikat("2026-03-05", Line("1930", credit_amount=820), Line("6110", debit_amount=820))
  await b.bank_row(b.cash1930, "2026-03-05", -820, booked)
  # 1:N slices: paid in part (listed with its remainder), paid in full (only with include_matched).
  partly = await b.verifikat("2026-03-10", Line("1930", debit_amount=1000), Line("3001", credit_amount=1000))
  await b.slice(partly, "2026-03-10", 400)
  fully = await b.verifikat("2026-03-11", Line("1930", debit_amount=600), Line("3001", credit_amount=600))
  await b.slice(fully, "2026-03-11", 250)
  await b.slice(fully, "2026-03-12", 350)
  # An own-account transfer whose 1940 leg a 1940 row books: still open on 1930.
  transfer = await b.verifikat("2026-03-15", Line("1930", credit_amount=2000), Line("1940", debit_amount=2000))
  await b.bank_row(b.cash1940, "2026-03-15", 2000, transfer)
  return b


def in_rpc_order(lines: Rows) -> Rows:
  """The whole RPC's rows as the paged read ordered them: entry_date, voucher_number, line_id."""
  return sorted((db.plain_row(line) for line in lines), key=lambda line: (line["entry_date"], line["voucher_number"], line["line_id"]))


def seeded(lines: Rows, day: str) -> Rows:
  return [line for line in lines if line["entry_date"] == day and line["entry_description"] == f"Verifikat {day}"]


WINDOWS: tuple[tuple[str | None, str | None], ...] = ((None, None), ("2026-01-01", "2026-12-31"), ("2025-06-01", None))


class TestTheBankReconciliationCandidateLists:
  async def test_answer_what_their_rpcs_answer_line_for_line_and_in_their_order(self, session: AsyncSession) -> None:
    b = await seed(session)
    async with as_user(session, b.user_id, b.company_id):
      for account in ("1930", "1940"):
        for start, end in WINDOWS:
          label = f"{account} {start or '-'}..{end or '-'}"
          since, until = (date.fromisoformat(d) if d else None for d in (start, end))

          whole = await get_unlinked_gl_lines(session, b.company_id, account, since, until)
          unlinked = await fetch_unlinked_gl_lines(session, b.company_id, account, start, end)
          assert unlinked == in_rpc_order([asdict(line) for line in whole]), f"unlinked {label}"

          for include_matched in (False, True):
            matching = await fetch_gl_lines_for_matching(session, b.company_id, account, start, end, include_matched)
            before = await get_account_gl_lines_for_matching(session, b.company_id, account, start, end, include_matched=include_matched)
            assert matching == in_rpc_order(before), f"matching {label} include_matched={include_matched}"

      every = await fetch_unlinked_gl_lines(session, b.company_id, "1930")
      with_matched = await fetch_gl_lines_for_matching(session, b.company_id, "1930", None, None, True)
      open_lines = await fetch_gl_lines_for_matching(session, b.company_id, "1930")

    # The lists are the ones the seed means: past a page, verifikat of two series on one day with one number, every shape
    # judged.
    assert len(every) > 2000
    ties = [
      line
      for before, line in zip(every, every[1:], strict=False)
      if (line["entry_date"], line["voucher_number"]) == (before["entry_date"], before["voucher_number"]) and line["voucher_series"] != before["voucher_series"]
    ]
    assert len(ties) > 50
    assert len(seeded(every, "2026-04-30")) == 1100
    assert seeded(every, "2026-01-01") == []
    assert [line["source_type"] for line in seeded(every, "2026-02-10")] == ["opening_balance"]
    assert [*seeded(every, "2026-03-01"), *seeded(every, "2026-03-02"), *seeded(every, "2026-03-05")] == []
    assert [line["remaining_amount"] for line in seeded(every, "2026-03-10")] == [600]
    assert seeded(every, "2026-03-11") == []
    # The transfer's 1930 leg: a 1940 row holds the verifikat, no 1930 row does (20261129103517).
    assert [(line["credit_amount"], line["linked_elsewhere"]) for line in seeded(every, "2026-03-15")] == [(2000, True)]
    assert [line["linked_transaction_count"] for line in seeded(with_matched, "2026-03-11")] == [2]
    assert [line["credit_amount"] for line in seeded(open_lines, "2026-03-15")] == [2000]

  async def test_compute_the_window_once_and_judge_each_verifikat_once(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    b = await seed(session)
    handed: list[list[UUID]] = []
    for name in ("bank_account_unlinked_lines", "bank_account_candidate_lines"):
      predicate = getattr(candidates, name)

      async def recorded(*args: Any, _predicate: Any = predicate) -> Rows:
        handed.append(list(args[-1]))
        return await _predicate(*args)

      monkeypatch.setattr(candidates, name, recorded)

    async with as_user(session, b.user_id, b.company_id):
      for include_matched in (None, True):
        handed.clear()
        async with statements(session) as seen:
          if include_matched is None:
            read = await fetch_unlinked_gl_lines(session, b.company_id, "1930")
          else:
            read = await fetch_gl_lines_for_matching(session, b.company_id, "1930", None, None, include_matched)
        assert len(read) > 2000
        # The whole window is computed once, by the narrowing.
        assert sum(bool(re.search(r"settled_here AS MATERIALIZED", s)) for s in seen) == 1
        # Each verifikat the narrowing names is handed to the predicate in one slice, of at most 500.
        assert sum(bool(re.search(r"hits AS MATERIALIZED", s)) for s in seen) == len(handed) == 3
        named = await candidates.bank_account_candidate_entries(session, b.company_id, "1930", None, None, bool(include_matched))
        assert sorted(i for part in handed for i in part) == sorted(named)
        assert max(len(part) for part in handed) <= candidates.CANDIDATE_ENTRY_SLICE == 500

  async def test_tell_a_signed_in_user_of_another_company_nothing(self, session: AsyncSession) -> None:
    b = await seed(session)
    stranger = await insert_user(session)
    elsewhere = await insert_company(session, stranger)
    await insert_company_member(session, elsewhere, stranger, "owner")

    async with as_user(session, stranger, elsewhere):
      async with statements(session) as seen:
        assert await fetch_unlinked_gl_lines(session, b.company_id, "1930") == []
        assert await fetch_gl_lines_for_matching(session, b.company_id, "1930", None, None, True) == []
      assert sum("settled_here AS MATERIALIZED" in s for s in seen) == 2
      assert not any("hits AS MATERIALIZED" in s for s in seen)
      # Nothing because the narrowing names nothing, not because a read failed: the matching read answers [] on a failure too.
      assert await candidates.bank_account_unlinked_entries(session, b.company_id, "1930", None, None) == []
      assert await candidates.bank_account_candidate_entries(session, b.company_id, "1930", None, None, True) == []
