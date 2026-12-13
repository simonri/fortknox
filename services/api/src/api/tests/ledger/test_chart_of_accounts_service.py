"""Port of src/lib/bookkeeping/__tests__/chart-of-accounts-service.test.ts: the chart-of-accounts rules every door
shares (api.accounts.chart_of_accounts_service).

The TS queued mock Supabase results and asserted on the recorded calls. Here the service runs against the migrated
database: a queued row is a row the test inserts, and "writes nothing" is checked on the SQL the session sends (no
INSERT, UPDATE or DELETE statement) together with the table's contents. vat's rules are the TS bodies owner_fakes
installs while api.vat.service is a stub.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import structlog
from api.accounts.chart_of_accounts_service import (
  account_class_type_conflict,
  activate_accounts,
  create_account,
  deactivate_accounts,
  delete_account,
  update_account,
)
from api.accounts.ops import LedgerOperationContext
from api.models.user import User
from api.tests.ledger.conftest import account_row, insert_account, insert_entry, insert_period
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

_WRITES = ("INSERT", "UPDATE", "DELETE")


@asynccontextmanager
async def statements(session: AsyncSession) -> AsyncIterator[list[str]]:
  """Every SQL statement the session sends while the block runs (the TS's recorded `calls`)."""
  seen: list[str] = []
  engine = session.get_bind().engine

  def record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
    seen.append(statement)

  event.listen(engine, "before_cursor_execute", record)
  try:
    yield seen
  finally:
    event.remove(engine, "before_cursor_execute", record)


def writes(seen: list[str]) -> list[str]:
  return [s for s in seen if s.lstrip().upper().startswith(_WRITES)]


@pytest.fixture
def ctx(session: AsyncSession, company: UUID, user: User) -> LedgerOperationContext:
  return LedgerOperationContext(session=session, company_id=company, log=structlog.get_logger("test"), user_id=user.id)


async def chart_numbers(session: AsyncSession, company_id: UUID) -> list[str]:
  rows = await session.execute(text("SELECT account_number FROM chart_of_accounts WHERE company_id = :c ORDER BY 1"), {"c": company_id})
  return list(rows.scalars())


class TestAccountClassTypeConflict:
  def test_accepts_the_types_each_bas_class_holds(self) -> None:
    assert account_class_type_conflict("1930", "asset") is None
    assert account_class_type_conflict("2081", "equity") is None
    assert account_class_type_conflict("2440", "liability") is None
    assert account_class_type_conflict("3001", "revenue") is None
    assert account_class_type_conflict("6570", "expense") is None
    assert account_class_type_conflict("8310", "revenue") is None
    assert account_class_type_conflict("8410", "expense") is None

  def test_keeps_untaxed_reserves_to_the_21xx_group(self) -> None:
    assert account_class_type_conflict("2110", "untaxed_reserves") is None
    assert account_class_type_conflict("2129", "untaxed_reserves") is None
    assert account_class_type_conflict("2150", "untaxed_reserves") is None
    assert "21xx" in (account_class_type_conflict("2440", "untaxed_reserves") or "")
    assert "21xx" in (account_class_type_conflict("2099", "untaxed_reserves") or "")
    assert "21xx" in (account_class_type_conflict("5999", "untaxed_reserves") or "")

  def test_refuses_a_type_the_class_cannot_hold(self) -> None:
    assert "class 2" in (account_class_type_conflict("2999", "expense") or "")
    assert "class 1" in (account_class_type_conflict("1930", "liability") or "")
    assert "class 3" in (account_class_type_conflict("3001", "expense") or "")

  def test_leaves_the_free_use_classes_0_and_9_unconstrained(self) -> None:
    assert account_class_type_conflict("9100", "expense") is None
    assert account_class_type_conflict("0100", "asset") is None


BASE = {"account_name": "Konto", "normal_balance": "credit"}


@pytest.mark.asyncio
class TestCreateAccount:
  async def test_creates_a_21xx_untaxed_reserves_account(self, ctx: LedgerOperationContext) -> None:
    outcome = await create_account(ctx, {**BASE, "account_number": "2129", "account_type": "untaxed_reserves"})
    assert (outcome.ok, outcome.created) == (True, True)
    assert outcome.data is not None and outcome.data["account_number"] == "2129"

  async def test_refuses_untaxed_reserves_outside_21xx_before_touching_the_database(self, ctx: LedgerOperationContext, session: AsyncSession) -> None:
    async with statements(session) as seen:
      outcome = await create_account(ctx, {**BASE, "account_number": "2440", "account_type": "untaxed_reserves"})
    assert (outcome.ok, outcome.code) == (False, "ACCOUNT_TYPE_CLASS_CONFLICT")
    assert seen == []

  async def test_prefills_a_bas_number_and_lets_explicit_values_win_a_dry_run_only_reads(
    self, ctx: LedgerOperationContext, session: AsyncSession, company: UUID
  ) -> None:
    async with statements(session) as seen:
      outcome = await create_account(ctx, {"account_number": "5410", "account_name": "Verktyg", "sru_code": None}, dry_run=True)
    assert (outcome.ok, outcome.dry_run) == (True, True)
    assert outcome.preview is not None
    assert {k: outcome.preview[k] for k in ("account_name", "account_type", "normal_balance", "plan_type", "sru_code", "source")} == {
      "account_name": "Verktyg",
      "account_type": "expense",
      "normal_balance": "debit",
      "plan_type": "full_bas",
      "sru_code": None,  # explicit None: no prefill
      "source": "bas_2026",
    }
    assert writes(seen) == []
    assert await chart_numbers(session, company) == []

  async def test_writes_vat_box_and_derives_the_booking_rate_from_a_treatment(self, ctx: LedgerOperationContext, session: AsyncSession, company: UUID) -> None:
    await create_account(
      ctx,
      {
        "account_number": "2617",
        "account_name": "Utgående moms tjänster utanför EU",
        "account_type": "liability",
        "normal_balance": "credit",
        "vat_box": "30",
      },
    )
    row = await account_row(session, company, "2617")
    assert (row["vat_box"], row["account_class"]) == ("30", 2)

    await create_account(
      ctx,
      {
        "account_number": "4056",
        "account_name": "Inköp varor EU",
        "account_type": "expense",
        "normal_balance": "debit",
        "default_vat_treatment": "reverse_charge_eu_goods",
      },
    )
    assert (await account_row(session, company, "4056"))["default_vat_rate"] == Decimal("0.25")

  async def test_refuses_text_over_the_column_bounds(self, ctx: LedgerOperationContext) -> None:
    outcome = await create_account(ctx, {"account_number": "5410", "sru_code": "x" * 17})
    assert (outcome.ok, outcome.code) == (False, "VALIDATION_ERROR")
    assert outcome.details["field"] == "sru_code"


@pytest.mark.asyncio
class TestUpdateAccount:
  async def test_clears_a_text_field_on_an_empty_string_and_writes_only_what_was_sent(
    self, ctx: LedgerOperationContext, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_account(session, company, user.id, "5410", account_name="Förbrukningsinventarier")
    await session.execute(text("UPDATE chart_of_accounts SET description = 'Gammal', sru_code = '7513' WHERE company_id = :c"), {"c": company})
    async with statements(session) as seen:
      outcome = await update_account(ctx, "5410", {"description": ""})
    assert outcome.ok is True
    updates = [s for s in writes(seen) if "chart_of_accounts" in s]
    assert len(updates) == 1
    assert "SET description" in " ".join(updates[0].split())
    row = await account_row(session, company, "5410")
    assert (row["description"], row["sru_code"], row["account_name"]) == (None, "7513", "Förbrukningsinventarier")

  async def test_a_dry_run_reads_the_current_row_and_writes_nothing(
    self, ctx: LedgerOperationContext, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_account(session, company, user.id, "5410", account_name="Förbrukningsinventarier")
    async with statements(session) as seen:
      outcome = await update_account(ctx, "5410", {"is_active": False}, dry_run=True)
    assert (outcome.ok, outcome.dry_run) == (True, True)
    assert outcome.preview["changes"] == {"is_active": False}
    assert writes(seen) == []
    assert (await account_row(session, company, "5410"))["is_active"] is True


@pytest.mark.asyncio
class TestDeleteAccount:
  async def test_refuses_an_account_with_journal_lines_in_this_company(
    self, ctx: LedgerOperationContext, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_account(session, company, user.id, "5410", account_name="X")
    period = await insert_period(session, company, user.id)
    await insert_entry(session, company, user.id, period, [("5410", 1, 0), ("5410", 1, 0), ("1930", 0, 2)])
    async with statements(session) as seen:
      outcome = await delete_account(ctx, "5410")
    assert (outcome.ok, outcome.code) == (False, "ACCOUNT_IN_USE")
    assert outcome.details["usage_count"] == 2
    assert writes(seen) == []

  async def test_refuses_an_account_a_budget_uses_though_no_verifikat_does(
    self, ctx: LedgerOperationContext, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_account(session, company, user.id, "5410", account_name="X")
    period = await insert_period(session, company, user.id)
    budget = (
      await session.execute(
        text("INSERT INTO budgets (company_id, user_id, fiscal_period_id, name) VALUES (:c, :u, :fp, 'Budget 2026') RETURNING id"),
        {"c": company, "u": user.id, "fp": period},
      )
    ).scalar_one()
    await session.execute(
      text("INSERT INTO budget_lines (budget_id, company_id, account_number, month, amount) VALUES (:b, :c, '5410', '2026-02-01', 200)"),
      {"b": budget, "c": company},
    )
    async with statements(session) as seen:
      outcome = await delete_account(ctx, "5410")
    assert (outcome.ok, outcome.code) == (False, "ACCOUNT_IN_USE")
    assert "budget" in (outcome.message_sv or "")
    assert outcome.details == {"account_number": "5410", "usage_count": 0, "budget_id": str(budget)}
    assert writes(seen) == []

  async def test_deletes_an_account_no_verifikat_and_no_budget_uses(
    self, ctx: LedgerOperationContext, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_account(session, company, user.id, "5410", account_name="X")
    async with statements(session) as seen:
      outcome = await delete_account(ctx, "5410")
    assert outcome.ok is True
    assert outcome.data == {"deleted": True, "account_number": "5410"}
    assert len(writes(seen)) > 0
    assert await account_row(session, company, "5410") is None

  async def test_refuses_a_system_account_before_counting_usage(self, ctx: LedgerOperationContext, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_account(session, company, user.id, "1930", account_name="Bank", is_system_account=True)
    async with statements(session) as seen:
      outcome = await delete_account(ctx, "1930")
    assert (outcome.ok, outcome.code) == (False, "ACCOUNT_SYSTEM_DELETE")
    assert not any("journal_entry_lines" in s for s in seen)


@pytest.mark.asyncio
class TestActivateAndDeactivateAccounts:
  async def test_a_dry_run_activation_buckets_the_numbers_and_writes_nothing(
    self, ctx: LedgerOperationContext, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_account(session, company, user.id, "6570", is_active=False)
    await insert_account(session, company, user.id, "1930")
    async with statements(session) as seen:
      outcome = await activate_accounts(ctx, ["5410", "6570", "1930", "4999"], dry_run=True)
    assert (outcome.ok, outcome.dry_run) == (True, True)
    assert {k: outcome.preview[k] for k in ("to_reactivate", "skipped", "unknown")} == {"to_reactivate": ["6570"], "skipped": 1, "unknown": ["4999"]}
    assert writes(seen) == []
    assert await chart_numbers(session, company) == ["1930", "6570"]

  async def test_deactivation_skips_system_and_used_accounts_unless_include_used(
    self, ctx: LedgerOperationContext, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_account(session, company, user.id, "1930", is_system_account=True)
    await insert_account(session, company, user.id, "6991")
    await insert_account(session, company, user.id, "7699")
    period = await insert_period(session, company, user.id)
    for _ in range(2):
      await insert_entry(session, company, user.id, period, [("7699", 1, 0), ("7699", 1, 0), ("1930", 0, 2)])
    outcome = await deactivate_accounts(ctx, ["1930", "6991", "7699"], False)
    assert outcome.ok is True
    assert {k: outcome.data[k] for k in ("deactivated", "skipped_system", "skipped_used")} == {
      "deactivated": 1,
      "skipped_system": ["1930"],
      "skipped_used": ["7699"],
    }
    assert (await account_row(session, company, "6991"))["is_active"] is False
    assert (await account_row(session, company, "7699"))["is_active"] is True
