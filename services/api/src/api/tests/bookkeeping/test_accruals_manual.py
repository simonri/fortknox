"""Port of the readAccrualRoom cases of src/lib/bookkeeping/accruals/__tests__/manual.test.ts (2 of its cases; the
creating and cancelling ones are bookkeeping.api.14's), against real rows, with the account rules its other cases read
through the same helpers (what other plans have left, the origin's cap, the ingående balans, the refusals).
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.accruals_manual import read_accrual_room
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.fixtures.pg import Seeded, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class Ledger:
  def __init__(self, session: AsyncSession, s: Seeded) -> None:
    self.session = session
    self.s = s
    self.number = 0

  async def entry(self, day: str, lines: list[tuple[str, int, int]], *, source: str = "import", status: str = "posted") -> str:
    self.number += 1
    await self.session.execute(text("SET LOCAL session_replication_role = replica"))
    entry_id = await scalar(
      self.session,
      """INSERT INTO journal_entries (user_id, company_id, fiscal_period_id, voucher_series, voucher_number, entry_date,
         description, source_type, status, committed_at)
         VALUES (:u, :c, :p, 'A', :n, :d, 'Försäkring', :src, :st, now()) RETURNING id::text""",
      u=self.s.user_id,
      c=self.s.company_id,
      p=self.s.fiscal_period_id,
      n=self.number,
      d=date.fromisoformat(day),
      src=source,
      st=status,
    )
    for account, debit, credit in lines:
      await self.session.execute(
        text("INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount) VALUES (CAST(:e AS uuid), :a, :d, :k)"),
        {"e": entry_id, "a": account, "d": debit, "k": credit},
      )
    await self.session.execute(text("SET LOCAL session_replication_role = origin"))
    return entry_id

  async def plan(self, months: list[tuple[str, int, str]], *, status: str = "active", direction: str = "expense") -> None:
    await self.session.execute(text("SET LOCAL session_replication_role = replica"))
    schedule = await scalar(
      self.session,
      """INSERT INTO accrual_schedules (user_id, company_id, direction, source_kind, supplier_invoice_id, invoice_id,
         balance_account, target_account, total_amount,
                                        period_start, period_end, months, posting_floor_date, status, description)
         VALUES (:u, :c, :dir, 'invoice', CAST(:si AS uuid), CAST(:inv AS uuid), '1730', '6310', :t, DATE '2026-01-01', DATE '2026-12-31', :n,
         DATE '2026-01-01', :st, 'x') RETURNING id""",
      u=self.s.user_id,
      c=self.s.company_id,
      dir=direction,
      si=str(uuid4()) if direction == "expense" else None,
      inv=None if direction == "expense" else str(uuid4()),
      t=sum(m[1] for m in months),
      n=len(months),
      st=status,
    )
    for month, amount, state in months:
      await self.session.execute(
        text("""INSERT INTO accrual_schedule_installments (user_id, company_id, schedule_id, period_month, amount, status, journal_entry_id)
                VALUES (:u, :c, :s, :m, :a, :st, CASE WHEN :st = 'posted' THEN gen_random_uuid() END)"""),
        {"u": self.s.user_id, "c": self.s.company_id, "s": schedule, "m": date.fromisoformat(month), "a": amount, "st": state},
      )
    await self.session.execute(text("SET LOCAL session_replication_role = origin"))

  async def room(self, **input_: Any) -> Any:
    return await read_accrual_room(self.session, UUID(str(self.s.company_id)), {"direction": "expense", "balance_account": "1730", **input_})


@pytest_asyncio.fixture
async def ledger(session: AsyncSession) -> Ledger:
  s = await seed_company(session)
  await insert_accounts(session, s.company_id, s.user_id, "1730", "1790", "1930", "2099", "2970", "6310")
  return Ledger(session, s)


async def insurance(ledger: Ledger) -> str:
  """Fortnox booked a 12 000 kr annual insurance on 1730 in January and dissolved January to June."""
  origin = await ledger.entry("2026-01-10", [("1730", 12000, 0), ("1930", 0, 12000)])
  for month in range(1, 7):
    await ledger.entry(f"2026-{month:02d}-28", [("6310", 1000, 0), ("1730", 0, 1000)])
  return origin


class TestReadAccrualRoom:
  async def test_answers_what_remains_for_the_dialog_prefill(self, ledger: Ledger) -> None:
    outcome = await ledger.room(origin_journal_entry_id=await insurance(ledger))
    assert outcome.ok
    assert outcome.data == {
      "balance_account": "1730",
      "direction": "expense",
      "deferral": True,
      "ledger_balance_sek": 6000,
      "planned_sek": 0,
      "origin_amount_sek": 12000,
      "available_sek": 6000,
    }

  async def test_answers_no_room_for_an_upplupen_post(self, ledger: Ledger) -> None:
    outcome = await ledger.room(direction="revenue", balance_account="1790")
    assert outcome.ok
    assert outcome.data["deferral"] is False
    assert outcome.data["available_sek"] is None


class TestWhatTheRoomReads:
  async def test_subtracts_the_months_other_active_plans_in_the_direction_have_not_posted(self, ledger: Ledger) -> None:
    origin = await insurance(ledger)
    await ledger.plan([("2026-07-01", 1500, "pending"), ("2026-06-01", 700, "posted")])
    await ledger.plan([("2026-08-01", 900, "pending")], status="cancelled")
    await ledger.plan([("2026-08-01", 800, "pending")], direction="revenue")
    data = (await ledger.room(origin_journal_entry_id=origin)).data
    assert (data["planned_sek"], data["available_sek"]) == (1500, 4500)

  async def test_never_allows_more_than_the_origin_put_there_nor_less_than_zero(self, ledger: Ledger) -> None:
    await insurance(ledger)
    small = await ledger.entry("2026-03-01", [("1730", 500, 0), ("1930", 0, 500)])
    assert (await ledger.room(origin_journal_entry_id=small)).data["available_sek"] == 500
    await ledger.plan([("2026-07-01", 9000, "pending")])
    assert (await ledger.room(origin_journal_entry_id=small)).data["available_sek"] == 0

  async def test_reads_a_forutbetald_intakt_on_29xx_as_a_credit_balance(self, ledger: Ledger) -> None:
    origin = await ledger.entry("2026-02-01", [("1930", 900, 0), ("2970", 0, 900)])
    data = (await ledger.room(direction="revenue", balance_account="2970", origin_journal_entry_id=origin)).data
    assert (data["ledger_balance_sek"], data["available_sek"]) == (900, 900)

  async def test_without_an_origin_takes_the_ingaende_balans_through_the_plans_first_month(self, ledger: Ledger) -> None:
    refused = await ledger.room(period_start="2026-07-01")
    assert (refused.ok, refused.code, refused.details) == (False, "ACCRUAL_OPENING_BALANCE_MISSING", {"balance_account": "1730"})
    await ledger.entry("2026-01-01", [("1730", 4000, 0), ("2099", 0, 4000)], source="opening_balance")
    data = (await ledger.room(period_start="2026-01-15")).data
    assert (data["origin_amount_sek"], data["available_sek"]) == (4000, 4000)

  async def test_refuses_an_origin_that_does_not_stand_or_put_nothing_on_the_account(self, ledger: Ledger) -> None:
    reversed_ = await ledger.entry("2026-02-01", [("1730", 100, 0), ("1930", 0, 100)], status="reversed")
    draft = await ledger.entry("2026-02-01", [("1730", 100, 0), ("1930", 0, 100)], status="draft")
    elsewhere = await ledger.entry("2026-02-01", [("6310", 100, 0), ("1930", 0, 100)])
    credit = await ledger.entry("2026-02-01", [("1930", 100, 0), ("1730", 0, 100)])
    codes = [(await ledger.room(origin_journal_entry_id=e)).code for e in (reversed_, draft, elsewhere, credit)]
    assert codes == ["ACCRUAL_ORIGIN_REVERSED", "ACCRUAL_ORIGIN_NOT_FOUND", "ACCRUAL_ORIGIN_ACCOUNT_MISSING", "ACCRUAL_ORIGIN_ACCOUNT_MISSING"]

  async def test_refuses_an_account_that_is_no_interim_account(self, ledger: Ledger) -> None:
    assert (await ledger.room(balance_account="1930")).code == "ACCRUAL_BALANCE_ACCOUNT_INVALID"

  async def test_answers_accrual_room_failed_when_a_read_fails(self, ledger: Ledger) -> None:
    outcome = await ledger.room(origin_journal_entry_id="not-a-uuid")
    assert (outcome.ok, outcome.code) == (False, "ACCRUAL_ROOM_FAILED")
    assert outcome.error is not None
