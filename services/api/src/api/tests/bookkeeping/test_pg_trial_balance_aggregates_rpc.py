"""Port of tests/pg/trial-balance-aggregates-rpc.pg.test.ts: get_trial_balance_aggregates (migration 20260910163731,
issue #2470, rebuilt on result_closing_entry_ids by 20260924202408), ported early by bookkeeping.tests.02 into
api.bookkeeping.trial_balance_aggregates.

- The base set is the period's posted AND reversed entries, minus the excluded (opening-balance) entry.
- 'include' keeps the year-end chain.
- 'exclude-final' drops only the result transfers into equity (closing's result_closing_entry_ids) and fails closed on
  a closed period without the link unless closed_externally.
- 'exclude-all-year-end' drops every year_end entry plus stornos and corrections of REVERSED year-end entries,
  company-wide, and a resultatavslut booked outside the year-end run that zeroes the result accounts it books (closing's
  year_end_chain_entry_ids, 20261024140100), on both the summary and the line-level path.
- A from/to range buckets [period_start, from) as 'rollforward' and [from, to] as 'period'.
- `dimensions` is jsonb containment on the line.
- SECURITY INVOKER: a non-member gets nothing.

result_closing_entry_ids is closing's (a PortStub until closing lands). Every case that reads 'exclude-final' past the
fail-closed check, or calls result_closing_entry_ids, is needs_stub with its full scenario; where such a case also
asserts an 'include' read, that half runs now as a twin. year_end_chain_entry_ids is closing's too: the cases about its
resultatavslut part are needs_stub, the others run on a stand-in for its year-end chain (owner_fakes).
"""

import json
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import trial_balance_aggregates
from api.bookkeeping.journal_rpc import RpcError
from api.bookkeeping.trial_balance_aggregates import TrialBalanceAggregate, get_trial_balance_aggregates
from api.closing import service as closing_service
from api.closing.service import result_closing_entry_ids, year_end_chain_entry_ids
from api.tests.fixtures.pg import Seeded, as_user, commit_checks, insert_fiscal_period, insert_user, scalar, seed_company
from api.tests.ledger import owner_fakes
from api.tests.ledger.owner_fakes import fake_if_stubbed
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def year_end_chain(monkeypatch: pytest.MonkeyPatch) -> None:
  """closing's year_end_chain_entry_ids while it is a PortStub: its year-end chain without the resultatavslut part."""
  fake_if_stubbed(monkeypatch, closing_service, "year_end_chain_entry_ids", owner_fakes.year_end_chain_entry_ids)
  monkeypatch.setattr(trial_balance_aggregates, "year_end_chain_entry_ids", closing_service.year_end_chain_entry_ids)


needs_result_closing = pytest.mark.needs_stub("api.closing.service.result_closing_entry_ids")
needs_year_end_chain = pytest.mark.needs_stub("api.closing.service.year_end_chain_entry_ids")

type TL = tuple[str, int | float | str, int | float | str] | tuple[str, int | float | str, int | float | str, dict[str, str]]


async def call(
  session: AsyncSession,
  s: Seeded,
  mode: str,
  *,
  from_date: date | None = None,
  to_date: date | None = None,
  exclude_entry_id: UUID | None = None,
  dimensions: dict[str, str] | None = None,
) -> list[TrialBalanceAggregate]:
  """The RPC on the summary path (a company starts built), held to the line-level path: the built marker is removed inside
  a rolled-back savepoint (the TS's callRpcOnPath)."""
  args = (session, s.company_id, s.fiscal_period_id, mode, from_date, to_date, exclude_entry_id, dimensions)
  rows = await get_trial_balance_aggregates(*args)
  built = "SELECT EXISTS (SELECT 1 FROM ledger_account_days_companies WHERE company_id = :c)"
  assert await scalar(session, built, c=s.company_id) is True
  savepoint = await session.begin_nested()
  await session.execute(text("DELETE FROM ledger_account_days_companies WHERE company_id = :c"), {"c": s.company_id})
  assert await get_trial_balance_aggregates(*args) == rows
  await savepoint.rollback()
  return rows


def bucket(rows: list[TrialBalanceAggregate], name: str) -> dict[str, dict[str, Decimal]]:
  """Account -> {debit, credit} for one bucket."""
  return {r["account_number"]: {"debit": r["debit"], "credit": r["credit"]} for r in rows if r["bucket"] == name}


def dc(debit: int | str, credit: int | str) -> dict[str, Decimal]:
  return {"debit": Decimal(debit), "credit": Decimal(credit)}


async def insert_journal_entry(
  session: AsyncSession,
  s: Seeded,
  *,
  voucher_number: int,
  lines: list[TL],
  status: str = "posted",
  source_type: str = "manual",
  entry_date: date = date(2026, 3, 15),
  reverses_id: UUID | None = None,
  correction_of_id: UUID | None = None,
  fiscal_period_id: UUID | None = None,
) -> UUID:
  """The TS insertJournalEntry: the header in its final status, then the lines, bypassing commit_journal_entry's
  voucher sequencing (fine for a read-side aggregate). An imported verifikat names a SIE batch
  (guard_sie_entry_provenance). A posted entry's balance check runs immediately, as the TS forced it."""
  entry_id = uuid4()
  batch = None
  if source_type == "import":
    batch = await scalar(
      session,
      """
      INSERT INTO sie_imports (company_id, user_id, filename, file_hash, sie_type, status)
      VALUES (:c, :u, 'tb-rpc-test.se', md5(gen_random_uuid()::text), 4, 'completed') RETURNING id
      """,
      c=s.company_id,
      u=s.user_id,
    )
  await session.execute(
    text("""
      INSERT INTO journal_entries
        (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, source_type,
         status, reverses_id, correction_of_id, import_batch_id, source_ordinal, source_content_hash)
      VALUES (:id, :u, :c, :fp, :n, 'A', :d, 'TB RPC test', :st, :status, :rev, :corr, :batch,
              CASE WHEN CAST(:batch AS uuid) IS NOT NULL THEN 0 END,
              CASE WHEN CAST(:batch AS uuid) IS NOT NULL THEN repeat('a', 64) END)
    """),
    {
      "id": entry_id,
      "u": s.user_id,
      "c": s.company_id,
      "fp": fiscal_period_id or s.fiscal_period_id,
      "n": voucher_number,
      "d": entry_date,
      "st": source_type,
      "status": status,
      "rev": reverses_id,
      "corr": correction_of_id,
      "batch": batch,
    },
  )
  for line in lines:
    dims: dict[str, str] = line[3] if len(line) == 4 else {}
    await session.execute(
      text("""
        INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, dimensions)
        VALUES (:je, :a, :d, :c, CAST(:dims AS jsonb))
      """),
      {"je": entry_id, "a": line[0], "d": Decimal(str(line[1])), "c": Decimal(str(line[2])), "dims": json.dumps(dims)},
    )
  if status == "posted":
    await commit_checks(session)
  return entry_id


async def set_period(session: AsyncSession, s: Seeded, sql: str, **params: Any) -> None:
  await session.execute(text(f"UPDATE fiscal_periods SET {sql} WHERE id = :fp"), {"fp": s.fiscal_period_id, **params})


async def set_status(session: AsyncSession, entry_id: UUID, status: str) -> None:
  await session.execute(text("UPDATE journal_entries SET status = :s WHERE id = :id"), {"s": status, "id": entry_id})


class FullScenario:
  def __init__(self, s: Seeded, ob_entry_id: UUID, closing_entry_id: UUID) -> None:
    self.s = s
    self.ob_entry_id = ob_entry_id
    self.closing_entry_id = closing_entry_id


async def seed_full_scenario(session: AsyncSession) -> FullScenario:
  """A linked OB entry, posted activity across three months, a reversed manual entry, a posted tax year_end entry, the
  posted final closing entry (linked as fiscal_periods.closing_entry_id) and an undone year-end chain (reversed
  year_end + its storno + a correction)."""
  s = await seed_company(session)
  ob = await insert_journal_entry(
    session, s, voucher_number=1, source_type="opening_balance", entry_date=date(2026, 1, 1), lines=[("1930", 5000, 0), ("2010", 0, 5000)]
  )
  await set_period(session, s, "opening_balance_entry_id = :e", e=ob)
  # January: revenue
  await insert_journal_entry(session, s, voucher_number=2, entry_date=date(2026, 1, 15), lines=[("3001", 0, 10000), ("2611", 0, 2500), ("1930", 12500, 0)])
  # February: expense, plus a REVERSED manual entry (in the base set)
  await insert_journal_entry(session, s, voucher_number=3, entry_date=date(2026, 2, 10), lines=[("5010", 3000, 0), ("1930", 0, 3000)])
  await insert_journal_entry(session, s, voucher_number=4, status="reversed", entry_date=date(2026, 2, 20), lines=[("3001", 0, 700)])
  # June: a draft never enters the base set
  await insert_journal_entry(session, s, voucher_number=5, status="draft", entry_date=date(2026, 6, 1), lines=[("5010", 99999, 0)])
  # December: posted tax year_end entry (kept by exclude-final)
  await insert_journal_entry(session, s, voucher_number=6, source_type="year_end", entry_date=date(2026, 12, 31), lines=[("8910", 1000, 0), ("2512", 0, 1000)])
  # December: the posted final closing entry, linked on the period
  closing = await insert_journal_entry(
    session, s, voucher_number=7, source_type="year_end", entry_date=date(2026, 12, 31), lines=[("8999", 5000, 0), ("2099", 0, 5000)]
  )
  await set_period(session, s, "closing_entry_id = :e", e=closing)
  # Undone year-end chain: reversed year_end + its storno + a correction
  reversed_ye = await insert_journal_entry(
    session, s, voucher_number=8, source_type="year_end", status="reversed", entry_date=date(2026, 12, 31), lines=[("8999", 400, 0), ("2099", 0, 400)]
  )
  await insert_journal_entry(
    session, s, voucher_number=9, source_type="storno", entry_date=date(2026, 12, 31), reverses_id=reversed_ye, lines=[("8999", 0, 400), ("2099", 400, 0)]
  )
  await insert_journal_entry(
    session,
    s,
    voucher_number=10,
    source_type="correction",
    entry_date=date(2026, 12, 31),
    correction_of_id=reversed_ye,
    lines=[("6200", 250, 0), ("1930", 0, 250)],
  )
  return FullScenario(s, ob, closing)


class TestGetTrialBalanceAggregates:
  async def test_include_covers_posted_and_reversed_entries_drops_only_the_excluded_ob_entry(self, session: AsyncSession) -> None:
    f = await seed_full_scenario(session)
    rows = await call(session, f.s, "include", exclude_entry_id=f.ob_entry_id)
    assert all(r["bucket"] == "period" for r in rows)
    tb = bucket(rows, "period")
    # OB entry excluded: 1930 period debit is 12500, not 17500; 2010 absent.
    assert tb["1930"] == dc(12500, 3250)
    assert "2010" not in tb
    # Reversed manual entry included; draft never.
    assert tb["3001"] == dc(0, 10700)
    assert tb["5010"] == dc(3000, 0)
    # Whole year-end chain present.
    assert tb["8999"] == dc(5400, 400)
    assert tb["2099"] == dc(400, 5400)
    assert tb["8910"] == dc(1000, 0)
    assert tb["6200"] == dc(250, 0)

  async def test_includes_the_ob_entry_when_exclude_entry_id_is_null(self, session: AsyncSession) -> None:
    f = await seed_full_scenario(session)
    tb = bucket(await call(session, f.s, "include"), "period")
    assert tb["1930"] == dc(17500, 3250)
    assert tb["2010"] == dc(0, 5000)

  @needs_result_closing
  async def test_exclude_final_drops_only_the_linked_posted_closing_entry_and_keeps_other_year_end_entries(self, session: AsyncSession) -> None:
    f = await seed_full_scenario(session)
    tb = bucket(await call(session, f.s, "exclude-final", exclude_entry_id=f.ob_entry_id), "period")
    # The final closing (8999 5000 / 2099 5000) is gone; the undone chain and the tax entry stay.
    assert tb["8999"] == dc(400, 400)
    assert tb["2099"] == dc(400, 400)
    assert tb["8910"] == dc(1000, 0)
    assert tb["2512"] == dc(0, 1000)
    assert tb["6200"] == dc(250, 0)
    assert tb["3001"] == dc(0, 10700)

  @needs_result_closing
  async def test_exclude_final_keeps_a_reversed_closing_entry_together_with_its_storno(self, session: AsyncSession) -> None:
    f = await seed_full_scenario(session)
    await set_status(session, f.closing_entry_id, "reversed")
    await insert_journal_entry(
      session,
      f.s,
      voucher_number=11,
      source_type="storno",
      entry_date=date(2026, 12, 31),
      reverses_id=f.closing_entry_id,
      lines=[("8999", 0, 5000), ("2099", 5000, 0)],
    )
    tb = bucket(await call(session, f.s, "exclude-final", exclude_entry_id=f.ob_entry_id), "period")
    # Closing 5000 + undone chain 400 on each side: the pairs net to zero.
    assert tb["8999"] == dc(5400, 5400)
    assert tb["2099"] == dc(5400, 5400)

  async def test_exclude_final_fails_closed_on_a_closed_period_without_closing_entry_id(self, session: AsyncSession) -> None:
    s = await seed_company(session, is_closed=True)
    with pytest.raises(RpcError, match="missing closing_entry_id") as raised:
      await call(session, s, "exclude-final")
    assert raised.value.sqlstate == "23514"
    # The other modes are unaffected.
    assert await call(session, s, "include") == []

  @needs_result_closing
  async def test_exclude_final_does_not_fail_closed_for_a_period_closed_externally(self, session: AsyncSession) -> None:
    # Book first, then klarmarkera: the period-lock trigger refuses writes into a closed period.
    s = await seed_company(session)
    await insert_journal_entry(session, s, voucher_number=1, entry_date=date(2026, 3, 1), lines=[("1930", 10, 0), ("3001", 0, 10)])
    await set_period(session, s, "is_closed = true, closed_at = now(), closed_externally = true")
    tb = bucket(await call(session, s, "exclude-final"), "period")
    assert tb["3001"] == dc(0, 10)

  async def test_exclude_all_year_end_drops_year_end_entries_plus_stornos_and_corrections_of_reversed_year_ends(self, session: AsyncSession) -> None:
    f = await seed_full_scenario(session)
    tb = bucket(await call(session, f.s, "exclude-all-year-end", exclude_entry_id=f.ob_entry_id), "period")
    assert tb["3001"] == dc(0, 10700)
    assert tb["5010"] == dc(3000, 0)
    for account in ("8999", "2099", "8910", "2512", "6200"):
      assert account not in tb
    # The correction's 1930 credit (250) disappears with it.
    assert tb["1930"] == dc(12500, 3000)

  async def test_exclude_all_year_end_keeps_stornos_of_ordinary_reversed_entries(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    plain = await insert_journal_entry(session, s, voucher_number=1, status="reversed", entry_date=date(2026, 4, 1), lines=[("5010", 100, 0)])
    await insert_journal_entry(
      session, s, voucher_number=2, source_type="storno", entry_date=date(2026, 4, 2), reverses_id=plain, lines=[("5010", 0, 100), ("2999", 100, 0)]
    )
    tb = bucket(await call(session, s, "exclude-all-year-end"), "period")
    assert tb["5010"] == dc(100, 100)

  async def test_exclude_all_year_end_chains_out_a_storno_of_a_year_end_reversed_in_another_period(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    prior = await insert_fiscal_period(session, s.user_id, s.company_id, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31))
    reversed_ye = await insert_journal_entry(
      session,
      s,
      fiscal_period_id=prior,
      voucher_number=1,
      source_type="year_end",
      status="reversed",
      entry_date=date(2025, 12, 31),
      lines=[("8999", 300, 0)],
    )
    await insert_journal_entry(
      session, s, voucher_number=2, source_type="storno", entry_date=date(2026, 1, 2), reverses_id=reversed_ye, lines=[("8999", 0, 300), ("2099", 300, 0)]
    )
    assert await call(session, s, "exclude-all-year-end") == []
    # ...while 'include' still sees it.
    assert bucket(await call(session, s, "include"), "period")["8999"] == dc(0, 300)

  async def test_buckets_period_start_to_from_as_rollforward_and_from_to_as_period_and_drops_entries_after_to(self, session: AsyncSession) -> None:
    f = await seed_full_scenario(session)
    rows = await call(session, f.s, "include", from_date=date(2026, 2, 1), to_date=date(2026, 6, 30), exclude_entry_id=f.ob_entry_id)
    roll = bucket(rows, "rollforward")
    period = bucket(rows, "period")
    # January lands in rollforward.
    assert roll["3001"] == dc(0, 10000)
    assert roll["1930"] == dc(12500, 0)
    # February in period.
    assert period["5010"] == dc(3000, 0)
    assert period["3001"] == dc(0, 700)
    assert period["1930"] == dc(0, 3000)
    # December is after to_date: in neither bucket.
    assert "8999" not in roll
    assert "8999" not in period

  async def test_emits_no_rollforward_bucket_when_from_equals_period_start_and_honours_to_alone(self, session: AsyncSession) -> None:
    f = await seed_full_scenario(session)
    from_start = await call(session, f.s, "include", from_date=date(2026, 1, 1), exclude_entry_id=f.ob_entry_id)
    assert not any(r["bucket"] == "rollforward" for r in from_start)
    assert bucket(from_start, "period")["8999"] == dc(5400, 400)

    to_only = await call(session, f.s, "include", to_date=date(2026, 1, 31), exclude_entry_id=f.ob_entry_id)
    assert not any(r["bucket"] == "rollforward" for r in to_only)
    assert bucket(to_only, "period")["3001"] == dc(0, 10000)
    assert "5010" not in bucket(to_only, "period")

  async def test_applies_the_closing_mode_inside_the_rollforward_bucket_too(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    # A year_end entry dated before the requested window must be chained out of the rollforward under
    # 'exclude-all-year-end' exactly as it is out of the period.
    await insert_journal_entry(session, s, voucher_number=1, source_type="year_end", entry_date=date(2026, 2, 1), lines=[("7832", 500, 0), ("1229", 0, 500)])
    await insert_journal_entry(session, s, voucher_number=2, entry_date=date(2026, 2, 2), lines=[("5010", 70, 0), ("1930", 0, 70)])
    rows = await call(session, s, "exclude-all-year-end", from_date=date(2026, 3, 1), to_date=date(2026, 3, 31))
    roll = bucket(rows, "rollforward")
    assert "7832" not in roll
    assert roll["5010"] == dc(70, 0)

  async def test_filters_lines_by_jsonb_containment_when_dimensions_is_given(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_journal_entry(
      session,
      s,
      voucher_number=1,
      entry_date=date(2026, 3, 1),
      lines=[("3001", 0, 100, {"6": "P001"}), ("3001", 0, 40, {"6": "P002"}), ("3001", 0, 7, {"6": "P001", "1": "KS01"}), ("1930", 147, 0)],
    )
    p001 = bucket(await call(session, s, "include", dimensions={"6": "P001"}), "period")
    assert p001["3001"] == dc(0, 107)
    assert "1930" not in p001
    # AND across keys.
    both = bucket(await call(session, s, "include", dimensions={"6": "P001", "1": "KS01"}), "period")
    assert both["3001"] == dc(0, 7)
    # An empty object matches every line, like no filter.
    none = bucket(await call(session, s, "include", dimensions={}), "period")
    assert none["3001"] == dc(0, 147)
    assert none["1930"] == dc(147, 0)

  async def test_sums_ore_exactly_numeric_not_float(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_journal_entry(
      session,
      s,
      voucher_number=1,
      entry_date=date(2026, 3, 1),
      lines=[("1930", "0.1", 0), ("1930", "0.2", 0), ("1930", "33.33", 0), ("3001", 0, "33.63")],
    )
    rows = await call(session, s, "include")
    line = next(r for r in rows if r["account_number"] == "1930")
    # Numeric verbatim: 33.63, never 33.629999...
    assert line["debit"] == Decimal("33.63")
    assert isinstance(line["debit"], Decimal)

  @needs_result_closing
  async def test_exclude_final_on_a_closed_period_with_the_link_set_drops_the_closing_entry_without_raising(self, session: AsyncSession) -> None:
    # The actual årsredovisning state: bokslut done, closing entry linked.
    f = await seed_full_scenario(session)
    await set_period(session, f.s, "is_closed = true, closed_at = now()")
    tb = bucket(await call(session, f.s, "exclude-final", exclude_entry_id=f.ob_entry_id), "period")
    assert tb["8999"] == dc(400, 400)
    assert tb["3001"] == dc(0, 10700)
    assert tb["8910"] == dc(1000, 0)

  async def test_applies_the_dimension_filter_inside_the_rollforward_bucket_too(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_journal_entry(
      session, s, voucher_number=1, entry_date=date(2026, 2, 1), lines=[("3001", 0, 100, {"6": "P001"}), ("3001", 0, 40, {"6": "P002"}), ("1930", 140, 0)]
    )
    await insert_journal_entry(session, s, voucher_number=2, entry_date=date(2026, 4, 10), lines=[("3001", 0, 9, {"6": "P001"}), ("1930", 9, 0)])
    rows = await call(session, s, "include", from_date=date(2026, 4, 1), to_date=date(2026, 4, 30), dimensions={"6": "P001"})
    assert bucket(rows, "rollforward")["3001"] == dc(0, 100)
    assert "1930" not in bucket(rows, "rollforward")
    assert bucket(rows, "period")["3001"] == dc(0, 9)

  @needs_result_closing
  async def test_exclude_final_a_reversed_closing_and_its_storno_net_to_zero_across_the_rollforward_period_split(self, session: AsyncSession) -> None:
    # reverseEntry allows a storno date after the original's, so a sub-range can put the reversed closing in
    # rollforward and the storno in period. The caller folds rollforward into IB; IB + period must still net out.
    s = await seed_company(session)
    closing = await insert_journal_entry(
      session, s, voucher_number=1, source_type="year_end", status="reversed", entry_date=date(2026, 6, 30), lines=[("8999", 5000, 0), ("2099", 0, 5000)]
    )
    await set_period(session, s, "closing_entry_id = :e", e=closing)
    await insert_journal_entry(
      session, s, voucher_number=2, source_type="storno", entry_date=date(2026, 7, 15), reverses_id=closing, lines=[("8999", 0, 5000), ("2099", 5000, 0)]
    )
    rows = await call(session, s, "exclude-final", from_date=date(2026, 7, 1), to_date=date(2026, 12, 31))
    assert bucket(rows, "rollforward")["8999"] == dc(5000, 0)
    assert bucket(rows, "period")["8999"] == dc(0, 5000)
    assert bucket(rows, "rollforward")["2099"] == dc(0, 5000)
    assert bucket(rows, "period")["2099"] == dc(5000, 0)

  async def test_rejects_an_unknown_closing_mode(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    with pytest.raises(RpcError, match="unknown closing mode") as raised:
      await call(session, s, "exclude-closing")
    assert raised.value.sqlstate == "22023"

  async def test_is_security_invoker_a_member_sees_the_rows_a_non_member_sees_none(self, session: AsyncSession) -> None:
    f = await seed_full_scenario(session)
    async with as_user(session, f.s.user_id):
      as_member = await call(session, f.s, "include", exclude_entry_id=f.ob_entry_id)
    assert bucket(as_member, "period")["1930"] == dc(12500, 3250)
    stranger = await insert_user(session)
    async with as_user(session, stranger):
      assert await call(session, f.s, "include", exclude_entry_id=f.ob_entry_id) == []


# ── Result transfers booked outside our year-end run ──────────────────────────────────────────────────────────────
# A year migrated from another system can carry that system's own resultatavslut as an ordinary imported verifikat
# (source_type 'import'), with no fiscal_periods.closing_entry_id.


async def closing_ids(session: AsyncSession, s: Seeded) -> list[str]:
  return [str(i) for i in await result_closing_entry_ids(session, s.company_id, s.fiscal_period_id)]


async def year_end_ids(session: AsyncSession, s: Seeded) -> list[str]:
  return [str(i) for i in await year_end_chain_entry_ids(session, s.company_id, s.fiscal_period_id)]


async def seed_migrated_year(session: AsyncSession) -> tuple[Seeded, UUID]:
  """A migrated year: activity, then the previous system's resultatavslut."""
  s = await seed_company(session)
  await insert_journal_entry(
    session, s, voucher_number=1, source_type="import", entry_date=date(2026, 5, 10), lines=[("1930", 12500, 0), ("3001", 0, 10000), ("2611", 0, 2500)]
  )
  await insert_journal_entry(session, s, voucher_number=2, source_type="import", entry_date=date(2026, 6, 10), lines=[("5010", 4000, 0), ("1930", 0, 4000)])
  imported_closing = await insert_journal_entry(
    session, s, voucher_number=3, source_type="import", entry_date=date(2026, 12, 31), lines=[("3001", 10000, 0), ("5010", 0, 4000), ("2099", 0, 6000)]
  )
  return s, imported_closing


async def seed_member_last_day_voucher(session: AsyncSession) -> Seeded:
  s = await seed_company(session)
  await insert_journal_entry(session, s, voucher_number=1, entry_date=date(2026, 5, 10), lines=[("1930", 12500, 0), ("3001", 0, 10000), ("2611", 0, 2500)])
  await insert_journal_entry(session, s, voucher_number=2, entry_date=date(2026, 6, 10), lines=[("5010", 4000, 0), ("1930", 0, 4000)])
  # The member moves 1 000 of the cost straight into equity.
  await insert_journal_entry(session, s, voucher_number=3, entry_date=date(2026, 12, 31), lines=[("5010", 0, 1000), ("2099", 1000, 0)])
  # Then our own resultatavslut closes what is left, linked on the period.
  closing = await insert_journal_entry(
    session, s, voucher_number=4, source_type="year_end", entry_date=date(2026, 12, 31), lines=[("3001", 10000, 0), ("5010", 0, 3000), ("2099", 0, 7000)]
  )
  await set_period(session, s, "closing_entry_id = :e", e=closing)
  return s


class TestResultClosingEntryIdsOnAMigratedYear:
  @needs_result_closing
  async def test_exclude_final_restores_the_resultatrakning_of_a_year_closed_by_an_imported_resultatavslut(self, session: AsyncSession) -> None:
    s, imported_closing = await seed_migrated_year(session)
    await set_period(session, s, "is_closed = true, closed_at = now(), closed_externally = true")
    pre_closing = bucket(await call(session, s, "exclude-final"), "period")
    assert pre_closing["3001"] == dc(0, 10000)
    assert pre_closing["5010"] == dc(4000, 0)
    assert "2099" not in pre_closing
    # The balance sheet view keeps it: 2099 carries årets resultat.
    full = bucket(await call(session, s, "include"), "period")
    assert full["3001"] == dc(10000, 10000)
    assert full["2099"] == dc(0, 6000)
    assert await closing_ids(session, s) == [str(imported_closing)]

  async def test_include_keeps_the_imported_resultatavslut_on_a_closed_migrated_year(self, session: AsyncSession) -> None:
    """The 'include' half of the case above, which needs no result_closing_entry_ids."""
    s, _ = await seed_migrated_year(session)
    await set_period(session, s, "is_closed = true, closed_at = now(), closed_externally = true")
    full = bucket(await call(session, s, "include"), "period")
    assert full["3001"] == dc(10000, 10000)
    assert full["2099"] == dc(0, 6000)

  @needs_result_closing
  async def test_recognises_a_resultatavslut_split_over_several_vouchers_and_a_hand_booked_one(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_journal_entry(
      session, s, voucher_number=1, source_type="import", entry_date=date(2026, 3, 1), lines=[("1930", 800, 0), ("3001", 0, 1000), ("6212", 200, 0)]
    )
    revenue = await insert_journal_entry(
      session, s, voucher_number=2, source_type="import", entry_date=date(2026, 12, 31), lines=[("3001", 1000, 0), ("2099", 0, 1000)]
    )
    expense = await insert_journal_entry(
      session, s, voucher_number=3, source_type="manual", entry_date=date(2026, 12, 31), lines=[("6212", 0, 200), ("2099", 200, 0)]
    )
    tb = bucket(await call(session, s, "exclude-final"), "period")
    assert tb["3001"] == dc(0, 1000)
    assert tb["6212"] == dc(200, 0)
    assert "2099" not in tb
    assert sorted(await closing_ids(session, s)) == sorted([str(revenue), str(expense)])

  @needs_result_closing
  async def test_drops_an_8999_to_2099_omforing_but_keeps_moves_between_result_accounts_via_8999(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_journal_entry(session, s, voucher_number=1, source_type="import", entry_date=date(2026, 3, 1), lines=[("1930", 500, 0), ("3001", 0, 500)])
    # Öresutjämning booked against 8999 on bokslutsdagen: result-internal, no equity line, so it is real activity.
    await insert_journal_entry(session, s, voucher_number=2, source_type="import", entry_date=date(2026, 12, 31), lines=[("3740", 0, 1), ("8999", 1, 0)])
    # The Fortnox-style omföring of årets resultat.
    omforing = await insert_journal_entry(
      session, s, voucher_number=3, source_type="import", entry_date=date(2026, 12, 31), lines=[("8999", 500, 0), ("2099", 0, 500)]
    )
    tb = bucket(await call(session, s, "exclude-final"), "period")
    assert tb["3001"] == dc(0, 500)
    assert tb["3740"] == dc(0, 1)
    assert tb["8999"] == dc(1, 0)
    assert "2099" not in tb
    assert await closing_ids(session, s) == [str(omforing)]

  @needs_result_closing
  async def test_keeps_entries_that_are_not_a_result_transfer_by_shape(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    # Against 2099 but before bokslutsdagen.
    await insert_journal_entry(session, s, voucher_number=1, source_type="import", entry_date=date(2026, 12, 30), lines=[("6992", 15, 0), ("2099", 0, 15)])
    # A private payment of a business cost in an enskild firma (2010).
    await insert_journal_entry(session, s, voucher_number=2, entry_date=date(2026, 12, 31), lines=[("6570", 40, 0), ("2010", 0, 40)])
    # Result and 2099, but also a balance-sheet account.
    await insert_journal_entry(session, s, voucher_number=3, entry_date=date(2026, 12, 31), lines=[("5010", 70, 0), ("2099", 0, 20), ("1930", 0, 50)])
    tb = bucket(await call(session, s, "exclude-final"), "period")
    assert tb["6992"] == dc(15, 0)
    assert tb["6570"] == dc(40, 0)
    assert tb["5010"] == dc(70, 0)
    assert await closing_ids(session, s) == []

  @needs_result_closing
  async def test_keeps_a_reversed_imported_resultatavslut_together_with_its_storno(self, session: AsyncSession) -> None:
    s, imported_closing = await seed_migrated_year(session)
    await set_status(session, imported_closing, "reversed")
    await insert_journal_entry(
      session,
      s,
      voucher_number=4,
      source_type="storno",
      entry_date=date(2026, 12, 31),
      reverses_id=imported_closing,
      lines=[("3001", 0, 10000), ("5010", 4000, 0), ("2099", 6000, 0)],
    )
    tb = bucket(await call(session, s, "exclude-final"), "period")
    # Activity 10000 + closing 10000 + storno 10000: the pair nets to zero.
    assert tb["3001"] == dc(10000, 20000)
    assert tb["2099"] == dc(6000, 6000)
    assert await closing_ids(session, s) == []

  @needs_result_closing
  async def test_returns_the_linked_closing_entry_of_our_own_year_end_run(self, session: AsyncSession) -> None:
    f = await seed_full_scenario(session)
    assert await closing_ids(session, f.s) == [str(f.closing_entry_id)]

  @needs_year_end_chain
  async def test_exclude_all_year_end_leaves_the_imported_resultatavslut_out_too_include_keeps_it(self, session: AsyncSession) -> None:
    s, imported_closing = await seed_migrated_year(session)
    operational = bucket(await call(session, s, "exclude-all-year-end"), "period")
    # The year before its resultatavslut (20261024140100), as for our own.
    assert operational["3001"] == dc(0, 10000)
    assert operational["5010"] == dc(4000, 0)
    assert "2099" not in operational
    full = bucket(await call(session, s, "include"), "period")
    assert full["3001"] == dc(10000, 10000)
    assert await year_end_ids(session, s) == [str(imported_closing)]

  @needs_result_closing
  async def test_a_members_own_last_day_voucher_against_2099_cannot_hide_a_cost(self, session: AsyncSession) -> None:
    # Any member can post a voucher of this shape. Dropping it is safe because the shape can only be a transfer of
    # result into equity: the statutory resultaträkning keeps the full activity and its result equals the booked 2099.
    s = await seed_member_last_day_voucher(session)
    pre_closing = bucket(await call(session, s, "exclude-final"), "period")
    full = bucket(await call(session, s, "include"), "period")
    # The full cost stays on the resultaträkning.
    assert pre_closing["5010"] == dc(4000, 0)
    rr_result = sum((v["credit"] - v["debit"] for account, v in pre_closing.items() if "3" <= account < "9"), Decimal(0))
    booked_2099 = full["2099"]["credit"] - full["2099"]["debit"]
    assert rr_result == 6000
    assert booked_2099 == 6000
    # The voucher itself stays in the ledger.
    assert full["5010"] == dc(4000, 4000)

  async def test_a_members_own_last_day_voucher_stays_in_the_ledger(self, session: AsyncSession) -> None:
    """The 'include' half of the case above: booked 2099 is 6000 and the member's voucher is in the ledger."""
    s = await seed_member_last_day_voucher(session)
    full = bucket(await call(session, s, "include"), "period")
    assert full["2099"]["credit"] - full["2099"]["debit"] == 6000
    assert full["5010"] == dc(4000, 4000)

  @needs_result_closing
  async def test_is_security_invoker_a_non_member_gets_an_empty_set(self, session: AsyncSession) -> None:
    s, imported_closing = await seed_migrated_year(session)
    stranger = await insert_user(session)
    async with as_user(session, stranger):
      assert await closing_ids(session, s) == []
    async with as_user(session, s.user_id):
      assert await closing_ids(session, s) == [str(imported_closing)]


# ── 'exclude-all-year-end' and a resultatavslut booked outside the run ────────────────────────────────────────────
# year_end_chain_entry_ids (20261024140100): besides the year_end chain, an entry of result_closing_entry_ids that books
# a result account outside 8990-8999 and leaves every such account it books at zero for the year.


async def seed_activity(session: AsyncSession) -> Seeded:
  """Revenue 1 000 and a cost of 200 during the year."""
  s = await seed_company(session)
  await insert_journal_entry(session, s, voucher_number=1, entry_date=date(2026, 3, 1), lines=[("1930", 800, 0), ("3001", 0, 1000), ("6212", 200, 0)])
  return s


@needs_year_end_chain
class TestYearEndChainEntryIdsAResultatavslutBookedOutsideTheYearEndRun:
  async def test_drops_a_resultatavslut_split_over_two_vouchers(self, session: AsyncSession) -> None:
    s = await seed_activity(session)
    revenue = await insert_journal_entry(
      session, s, voucher_number=2, source_type="import", entry_date=date(2026, 12, 31), lines=[("3001", 1000, 0), ("2099", 0, 1000)]
    )
    expense = await insert_journal_entry(session, s, voucher_number=3, entry_date=date(2026, 12, 31), lines=[("6212", 0, 200), ("2099", 200, 0)])
    assert sorted(await year_end_ids(session, s)) == sorted([str(revenue), str(expense)])
    tb = bucket(await call(session, s, "exclude-all-year-end"), "period")
    assert tb["3001"] == dc(0, 1000)
    assert tb["6212"] == dc(200, 0)
    assert "2099" not in tb

  async def test_keeps_an_ore_rounding_against_2099_and_a_pure_8999_omforing(self, session: AsyncSession) -> None:
    """The Resultatrapport lists 8999."""
    s = await seed_activity(session)
    await insert_journal_entry(
      session, s, voucher_number=2, source_type="import", entry_date=date(2026, 12, 31), lines=[("3740", 0, "0.37"), ("2099", "0.37", 0)]
    )
    await insert_journal_entry(
      session, s, voucher_number=3, source_type="import", entry_date=date(2026, 12, 31), lines=[("8999", "800.37", 0), ("2099", 0, "800.37")]
    )
    assert await year_end_ids(session, s) == []
    tb = bucket(await call(session, s, "exclude-all-year-end"), "period")
    assert tb["3740"] == dc(0, "0.37")
    assert tb["8999"] == dc("800.37", 0)
    assert tb["2099"] == dc("0.37", "800.37")

  async def test_keeps_a_voucher_that_books_the_result_a_second_time_and_one_that_moves_part_of_an_account(self, session: AsyncSession) -> None:
    s = await seed_activity(session)
    # Same sign as the year's revenue: 3001 ends at 2 000, not 0.
    await insert_journal_entry(session, s, voucher_number=2, source_type="import", entry_date=date(2026, 12, 31), lines=[("3001", 0, 1000), ("2099", 1000, 0)])
    # Moves 50 of the 200 cost into equity: 6212 ends at 150.
    await insert_journal_entry(session, s, voucher_number=3, entry_date=date(2026, 12, 31), lines=[("6212", 0, 50), ("2099", 50, 0)])
    assert await year_end_ids(session, s) == []
    tb = bucket(await call(session, s, "exclude-all-year-end"), "period")
    assert tb["3001"] == dc(0, 2000)
    assert tb["6212"] == dc(200, 50)

  async def test_keeps_a_resultatavslut_that_is_reversed_together_with_its_storno(self, session: AsyncSession) -> None:
    s, imported_closing = await seed_migrated_year(session)
    await set_status(session, imported_closing, "reversed")
    await insert_journal_entry(
      session,
      s,
      voucher_number=4,
      source_type="storno",
      entry_date=date(2026, 12, 31),
      reverses_id=imported_closing,
      lines=[("3001", 0, 10000), ("5010", 4000, 0), ("2099", 6000, 0)],
    )
    assert await year_end_ids(session, s) == []
    tb = bucket(await call(session, s, "exclude-all-year-end"), "period")
    assert tb["3001"] == dc(10000, 20000)

  async def test_returns_exactly_the_year_end_chain_for_our_own_year_end_run(self, session: AsyncSession) -> None:
    f = await seed_full_scenario(session)
    chain = (
      await session.execute(
        text("""
          SELECT e.id FROM journal_entries e
          WHERE e.fiscal_period_id = :fp
            AND (e.source_type = 'year_end'
                 OR e.reverses_id IN (SELECT id FROM journal_entries WHERE source_type = 'year_end' AND status = 'reversed')
                 OR e.correction_of_id IN (SELECT id FROM journal_entries WHERE source_type = 'year_end' AND status = 'reversed'))
          ORDER BY e.id
        """),
        {"fp": f.s.fiscal_period_id},
      )
    ).scalars()
    expected = [str(i) for i in chain]
    assert len(expected) == 5
    assert await year_end_ids(session, f.s) == expected

  async def test_is_security_invoker_a_non_member_gets_an_empty_set_a_member_the_resultatavslut(self, session: AsyncSession) -> None:
    s, imported_closing = await seed_migrated_year(session)
    stranger = await insert_user(session)
    async with as_user(session, stranger):
      assert await year_end_ids(session, s) == []
    async with as_user(session, s.user_id):
      assert await year_end_ids(session, s) == [str(imported_closing)]
