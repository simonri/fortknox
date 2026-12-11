"""Port of tests/pg/contract-revenue.pg.test.ts: pågående arbeten (K3 kapitel 23), migrations
20261027180109_contract_revenue.sql and 20261108174501_contract_revenue_bookings.sql.

Run against the kept schema: the adjustment account stays outside the momsdeklaration (the revenue_account CHECK
naming the fixed ruta map's and the ruta 05 exclusions' class 3 accounts, enforce_contract_revenue_account and
keep_contract_revenue_account_outside_vat), an account with posted lines outside the register's verifikat is refused
(contract_revenue_account_in_use), and the writer-role trigger on the settings and the uppdrag.

commit_contract_revenue and contract_revenue_register_balances are python_service RPCs not ported yet, so every case
that books through them is needs_stub on api.bookkeeping.contract_revenue (bookkeeping, engine.ts
commitContractRevenue). A case that books only at its end is split: the half before the booking runs now, the booking
half is a needs_stub test of its own.

RLS for a session (withUserContext) is the CompanyScoped hook, company_scope (PLAN 4.2): reads as ORM selects in the
scope, writes as raw SQL under it. Where Accounted's policies filtered a viewer's UPDATE or DELETE to nothing (rowCount
0), the kept enforce_company_writer_role refuses it with 42501 and the row stays. The invoicer: Fortknox has no RLS, so
what an invoicer reads is held by the route allowlist (api.auth.invoicer_role, FOLLOWUPS platform.delta.02), and its
read half is dropped here; its writes are refused by enforce_company_writer_role once caller_can_write_company excludes
the invoicer as the pin's does (tenancy.delta.08), so that half is behind_pin on the caller_can_write_company row.
"""

import json
from collections.abc import Awaitable, Sequence
from datetime import date
from decimal import Decimal
from itertools import count
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.contract_revenue import commit_contract_revenue, contract_revenue_register_balances
from api.companies.scoping import company_scope
from api.models.platform import ContractRevenueBooking, ContractRevenueContract, ContractRevenueSetting
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  commit_checks,
  insert_company_member,
  insert_draft_journal_entry,
  insert_fiscal_period,
  insert_lines,
  insert_posted_journal_entry,
  insert_user,
  refused,
  scalar,
  seed_company,
  step,
)
from api.tests.port_manifest import behind_pin
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

COMMIT = "api.bookkeeping.contract_revenue.commit_contract_revenue"
BALANCES = "api.bookkeeping.contract_revenue.contract_revenue_register_balances"

# The class 3 accounts (3000-3799) src/lib/vat/moms-box-mapping.ts VAT_ACCOUNT_TABLE and
# src/lib/reports/vat-revenue-accounts.ts RUTA_05_EXCLUDED_ACCOUNTS name at the pin; neither table is ported yet.
VAT_NAMED_CLASS_3 = (
  "3000", "3001", "3002", "3003", "3004", "3100", "3105", "3107", "3108", "3109", "3231", "3232", "3233",
  "3305", "3308", "3401", "3402", "3403", "3404", "3521", "3522",
)  # fmt: skip
RUTA_05_EXCLUDED_CLASS_3 = ("3211", "3212", "3220")

# src/lib/bokslut/pagaende-arbeten/calculator.ts DEFAULT_CONTRACT_REVENUE_ACCOUNTS (closing.api.15), with 3095 as the
# adjustment account.
ACCOUNTS = {
  "accruedRevenue": "1620",
  "billedInAdvance": "2450",
  "lossExpense": "6330",
  "lossProvision": "2290",
  "wipCosts": "1471",
  "wipCostsChange": "4970",
  "wipBilling": "2431",
  "revenueAdjustment": "3095",
}

_voucher_numbers = count(900)


async def run(session: AsyncSession, sql: str, **params: Any) -> None:
  await step(session, text(sql), params)


async def refusal_of(session: AsyncSession, call: Awaitable[Any]) -> tuple[str | None, str]:
  """The call must fail; it runs in a savepoint. Answers the SQLSTATE (the port's own refusal carries the SQL's
  ERRCODE as sqlstate or code) and the message."""
  try:
    async with session.begin_nested():
      await call
  except DBAPIError as e:
    cause = e.orig.__cause__ if e.orig is not None else None
    return getattr(cause, "sqlstate", None), str(cause or e)
  except Exception as e:
    return getattr(e, "sqlstate", None) or getattr(e, "code", None), str(e)
  raise AssertionError("expected the call to be refused")


async def insert_account(session: AsyncSession, company: Seeded, number: str, rate: Decimal | int | None = None) -> None:
  await run(
    session,
    """
    INSERT INTO chart_of_accounts
      (user_id, company_id, account_number, account_name, account_class,
       account_group, account_type, normal_balance, plan_type, is_system_account, default_vat_rate)
    VALUES (:u, :c, :number, :name, 3, :grp, 'revenue', 'credit', 'full_bas', false, :rate)
    ON CONFLICT DO NOTHING
    """,
    u=company.user_id,
    c=company.company_id,
    number=number,
    name=f"Konto {number}",
    grp=number[:2],
    rate=rate,
  )


SAVE_SETTINGS = text("""
  INSERT INTO contract_revenue_settings (company_id, user_id, method, revenue_account)
  VALUES (:c, :u, :method, :account)
  ON CONFLICT (company_id) DO UPDATE SET revenue_account = EXCLUDED.revenue_account, method = EXCLUDED.method
""")


async def save_settings(session: AsyncSession, company: Seeded, account: str, method: str = "successiv") -> None:
  await step(session, SAVE_SETTINGS, {"c": company.company_id, "u": company.user_id, "method": method, "account": account})


async def settings_refusal(session: AsyncSession, company: Seeded, account: str, method: str = "successiv") -> tuple[str | None, str]:
  async with refused(session) as refusal:
    await session.execute(SAVE_SETTINGS, {"c": company.company_id, "u": company.user_id, "method": method, "account": account})
  return refusal.sqlstate, refusal.message


async def elect_k3(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> None:
  await run(session, "UPDATE companies SET accounting_framework = 'k3' WHERE id = :c", c=company_id)
  async with session.begin_nested():
    updated = await session.execute(text("UPDATE fiscal_period_frameworks SET framework = 'k3' WHERE fiscal_period_id = :p"), {"p": fiscal_period_id})
  assert updated.rowcount == 1  # type: ignore[attr-defined]


async def k3_company(session: AsyncSession) -> Seeded:
  """The year and the company reported under K3."""
  company = await seed_company(session)
  await elect_k3(session, company.company_id, company.fiscal_period_id)
  return company


async def configured_company(session: AsyncSession) -> Seeded:
  """A K3 company with 3095 pinned and chosen as the adjustment account."""
  company = await k3_company(session)
  await insert_account(session, company, "3095", 0)
  await save_settings(session, company, "3095")
  return company


async def insert_draft(
  session: AsyncSession, company: Seeded, lines: Sequence[tuple[str, int, int]], *, entry_date: date = date(2026, 12, 31), user_id: UUID | None = None
) -> UUID:
  entry_id = await insert_draft_journal_entry(
    session, company, user_id=user_id, entry_date=entry_date, description="Successiv vinstavräkning", source_type="year_end"
  )
  await insert_lines(session, entry_id, [Line(account, debit_amount=debit, credit_amount=credit) for account, debit, credit in lines])
  return entry_id


def booking(accrued_revenue: int, **overrides: Any) -> dict[str, Any]:
  """What the Python side sends: the register's targets on the five position accounts, 1620 given."""
  return {
    "method": "successiv",
    "accounts": ACCOUNTS,
    "contracts": [{"id": "c1", "name": "Tak Storgatan 1", "uppdragsinkomst": 1_000_000}],
    "positions": [{"id": "c1", "netto": accrued_revenue}],
    "targets": {"1620": accrued_revenue, "2450": 0, "2290": 0, "1471": 0, "2431": 0},
    **overrides,
  }


async def commit(session: AsyncSession, company: Seeded, entry_id: UUID, payload: Any) -> int:
  return await commit_contract_revenue(session, company.company_id, entry_id, company.fiscal_period_id, payload)


async def book_adjustment(session: AsyncSession, company: Seeded, amount: int, target: int) -> UUID:
  """Draft and commit an adjustment that moves 1620 by `amount` against 3095, to `target`."""
  entry_id = await insert_draft(session, company, [("1620", amount, 0), ("3095", 0, amount)])
  await commit(session, company, entry_id, booking(target))
  return entry_id


async def register_balances(session: AsyncSession, company: Seeded) -> dict[str, Decimal]:
  return await contract_revenue_register_balances(session, company.company_id, date(2026, 12, 31))


async def hand_entry(
  session: AsyncSession, company: Seeded, *, source_type: str, description: str, entry_date: date, link: str, linked_id: UUID, lines_sql: str, **params: Any
) -> UUID:
  """A hand-made posted storno or rättelse verifikat. The TS's own transaction is a savepoint here, with the deferred
  balance checks run where its COMMIT ran them."""
  entry_id = uuid4()
  async with session.begin_nested():
    await session.execute(
      text(f"""
        INSERT INTO journal_entries
          (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series,
           entry_date, description, source_type, status, {link})
        VALUES (:id, :u, :c, :fp, :n, 'A', :d, :description, :source_type, 'draft', :linked)
      """),
      {
        "id": entry_id,
        "u": company.user_id,
        "c": company.company_id,
        "fp": company.fiscal_period_id,
        "n": next(_voucher_numbers),
        "d": entry_date,
        "description": description,
        "source_type": source_type,
        "linked": linked_id,
      },
    )
    await session.execute(text(lines_sql), {"id": entry_id, **params})
    await session.execute(text("UPDATE journal_entries SET status = 'posted' WHERE id = :id"), {"id": entry_id})
    await commit_checks(session)
  return entry_id


async def storno(session: AsyncSession, company: Seeded, entry_id: UUID, entry_date: date = date(2026, 12, 31)) -> UUID:
  storno_id = await hand_entry(
    session,
    company,
    source_type="storno",
    description="Storno",
    entry_date=entry_date,
    link="reverses_id",
    linked_id=entry_id,
    lines_sql="""
      INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount)
      SELECT :id, account_number, credit_amount, debit_amount FROM journal_entry_lines WHERE journal_entry_id = :orig
    """,
    orig=entry_id,
  )
  await run(session, "UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = :id", id=entry_id, s=storno_id)
  return storno_id


async def correction_of(session: AsyncSession, company: Seeded, entry_id: UUID, amount: int, entry_date: date) -> UUID:
  """A posted rättelse verifikat replacing `entry_id` (correction_of_id), moving 1620 by `amount`."""
  return await hand_entry(
    session,
    company,
    source_type="correction",
    description="Rättelse",
    entry_date=entry_date,
    link="correction_of_id",
    linked_id=entry_id,
    lines_sql="""
      INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount)
      VALUES (:id, '1620', :amount, 0), (:id, '3095', 0, :amount)
    """,
    amount=amount,
  )


async def insert_contract(session: AsyncSession, company: Seeded, name: str, value: int, cost: int) -> UUID:
  async with session.begin_nested():
    return (
      await session.execute(
        text("""
          INSERT INTO contract_revenue_contracts (company_id, user_id, name, figures_as_of, contract_value, expected_total_cost)
          VALUES (:c, :u, :name, '2026-12-31', :value, :cost) RETURNING id
        """),
        {"c": company.company_id, "u": company.user_id, "name": name, "value": value, "cost": cost},
      )
    ).scalar_one()


async def update_vat(session: AsyncSession, company: Seeded, account: str, change: str) -> None:
  await session.execute(text(f"UPDATE chart_of_accounts SET {change} WHERE company_id = :c AND account_number = :a"), {"c": company.company_id, "a": account})


async def seen_contracts(session: AsyncSession, contract_id: UUID) -> int:
  return len((await session.execute(select(ContractRevenueContract.id).where(ContractRevenueContract.id == contract_id))).all())


async def seen_settings(session: AsyncSession, company_id: UUID) -> int:
  return len((await session.execute(select(ContractRevenueSetting.id).where(ContractRevenueSetting.company_id == company_id))).all())


async def seen_bookings(session: AsyncSession, company_id: UUID) -> int:
  return len((await session.execute(select(ContractRevenueBooking.id).where(ContractRevenueBooking.company_id == company_id))).all())


async def member(session: AsyncSession, company: Seeded, role: str) -> UUID:
  user_id = await insert_user(session)
  await insert_company_member(session, company.company_id, user_id, role)
  return user_id


class TestTheAdjustmentAccountStaysOutsideTheMomsdeklaration:
  async def test_refuses_every_class_3_account_the_fixed_ruta_map_or_the_ruta_05_exclusions_name(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    named = [*VAT_NAMED_CLASS_3, *RUTA_05_EXCLUDED_CLASS_3]
    assert len(named) > 10
    for account in named:
      await insert_account(session, a, account, 0)
      code, _ = await settings_refusal(session, a, account)
      assert code == "23514", account

  async def test_refuses_an_account_outside_nettoomsattning_and_one_that_is_not_pinned_yet(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    await insert_account(session, a, "3910", 0)
    assert (await settings_refusal(session, a, "3910"))[0] == "23514"
    await insert_account(session, a, "3091", None)
    assert (await settings_refusal(session, a, "3091"))[0] == "23514"
    assert (await settings_refusal(session, a, "3092"))[0] == "23514"

  async def test_keeps_the_pinned_account_at_no_momskod_no_momsruta_and_momssats_0(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    await insert_account(session, a, "3090", 0)
    await save_settings(session, a, "3090")
    for change in ("default_vat_rate = 0.25", "default_vat_rate = NULL", "default_vat_treatment = 'standard_25'"):
      async with refused(session) as refusal:
        await update_vat(session, a, "3090", change)
      assert refusal.sqlstate == "23514", change
    # Another company's 3090 is its own.
    await insert_account(session, b, "3090", 0)
    await update_vat(session, b, "3090", "default_vat_rate = 0.25")

  async def test_refuses_an_account_with_posted_lines_outside_the_register_which_the_app_asks_first(self, session: AsyncSession) -> None:
    company = await k3_company(session)
    await insert_account(session, company, "3093", 0)
    await insert_posted_journal_entry(
      session, company, voucher_number=next(_voucher_numbers), lines=(Line("1930", debit_amount=500), Line("3093", credit_amount=500))
    )
    assert await scalar(session, "SELECT public.contract_revenue_account_in_use(:c, '3093')", c=company.company_id) is True
    code, message = await settings_refusal(session, company, "3093")
    assert code == "PT409"
    assert "CONTRACT_REVENUE_ACCOUNT_IN_USE" in message

  @pytest.mark.needs_stub(COMMIT)
  async def test_moves_the_settings_freely_an_account_the_register_booked_on_stays_pinned_one_it_never_touched_is_released(self, session: AsyncSession) -> None:
    company = await configured_company(session)
    await insert_account(session, company, "3096", 0)
    await insert_account(session, company, "3097", 0)
    # 3095 carries the register's verifikat; 3096 is chosen and left unused.
    await book_adjustment(session, company, 200_000, 200_000)
    await save_settings(session, company, "3096")
    await save_settings(session, company, "3097")
    async with refused(session) as refusal:
      await update_vat(session, company, "3095", "default_vat_rate = 0.25")
    assert refusal.sqlstate == "23514"
    await update_vat(session, company, "3096", "default_vat_rate = 0.25")
    # The register's own lines are no other use: 3095 can be chosen again.
    await save_settings(session, company, "3095")

  @pytest.mark.needs_stub(COMMIT)
  async def test_leaves_the_position_and_cost_accounts_free_to_edit_after_a_booking(self, session: AsyncSession) -> None:
    company = await configured_company(session)
    await run(
      session,
      """
      INSERT INTO chart_of_accounts
        (user_id, company_id, account_number, account_name, account_class,
         account_group, account_type, normal_balance, plan_type, is_system_account, default_vat_rate)
      VALUES (:u, :c, '2290', 'Övriga avsättningar', 2, '22', 'liability', 'credit', 'full_bas', false, NULL)
      """,
      u=company.user_id,
      c=company.company_id,
    )
    entry_id = await insert_draft(session, company, [("1620", 1_000, 0), ("3095", 0, 1_000), ("6330", 500, 0), ("2290", 0, 500)])
    await commit(session, company, entry_id, booking(1_000, targets={"1620": 1_000, "2450": 0, "2290": -500, "1471": 0, "2431": 0}))
    # What the account editor sends for a name change: the VAT fields as they are.
    await run(
      session,
      """
      UPDATE chart_of_accounts
         SET account_name = 'Övriga avsättningar, garantier', default_vat_rate = NULL, default_vat_treatment = NULL
       WHERE company_id = :c AND account_number = '2290'
      """,
      c=company.company_id,
    )
    await update_vat(session, company, "2290", "default_vat_rate = 0.25")
    # The adjustment account itself keeps its pin.
    async with refused(session) as refusal:
      await update_vat(session, company, "3095", "default_vat_rate = 0.25")
    assert refusal.sqlstate == "23514"

  async def test_lets_the_settings_be_saved_again_on_their_own_account_after_a_manual_line_on_it_and_not_chosen_anew(self, session: AsyncSession) -> None:
    company = await configured_company(session)
    await insert_account(session, company, "3096", 0)
    await insert_posted_journal_entry(
      session, company, voucher_number=next(_voucher_numbers), lines=(Line("1930", debit_amount=100), Line("3095", credit_amount=100))
    )
    # An upsert fires the INSERT trigger on its proposed row: a method change is no new choice.
    await save_settings(session, company, "3095", "fardigstallande")
    await save_settings(session, company, "3096")
    code, message = await settings_refusal(session, company, "3095")
    assert code == "PT409"
    assert "CONTRACT_REVENUE_ACCOUNT_IN_USE" in message


@pytest.mark.needs_stub(COMMIT)
class TestCommitContractRevenue:
  @pytest.mark.needs_stub(BALANCES)
  async def test_posts_the_adjustment_on_balansdagen_and_records_what_it_was_computed_from(self, session: AsyncSession) -> None:
    company = await configured_company(session)
    entry_id = await insert_draft(session, company, [("1620", 200_000, 0), ("3095", 0, 200_000)])
    assert await commit(session, company, entry_id, booking(200_000)) > 0

    assert await scalar(session, "SELECT status FROM journal_entries WHERE id = :id", id=entry_id) == "posted"
    rows = await session.execute(
      text("""
        SELECT balansdag::text AS balansdag, method, revenue_account, contracts, targets, held_before
          FROM contract_revenue_bookings WHERE journal_entry_id = :id
      """),
      {"id": entry_id},
    )
    assert [dict(row) for row in rows.mappings()] == [
      {
        "balansdag": "2026-12-31",
        "method": "successiv",
        "revenue_account": "3095",
        "contracts": [{"id": "c1", "name": "Tak Storgatan 1", "uppdragsinkomst": 1_000_000}],
        "targets": {"1620": 200_000, "2450": 0, "2290": 0, "1471": 0, "2431": 0},
        "held_before": {"1620": 0, "2450": 0, "2290": 0, "1471": 0, "2431": 0},
      }
    ]
    assert await register_balances(session, company) == {"1620": 200_000, "3095": -200_000}

  async def test_refuses_a_second_draft_computed_from_the_same_register_a_double_click_posts_once(self, session: AsyncSession) -> None:
    company = await configured_company(session)
    await book_adjustment(session, company, 200_000, 200_000)
    again = await insert_draft(session, company, [("1620", 200_000, 0), ("3095", 0, 200_000)])
    code, message = await refusal_of(session, commit(session, company, again, booking(200_000)))
    assert code == "PT409"
    assert "CONTRACT_REVENUE_STALE" in message
    # The change from what the register holds is what posts.
    change = await insert_draft(session, company, [("1620", 50_000, 0), ("3095", 0, 50_000)])
    assert await commit(session, company, change, booking(250_000))
    held_before = await scalar(session, "SELECT held_before FROM contract_revenue_bookings WHERE journal_entry_id = :id", id=change)
    assert Decimal(str(held_before["1620"])) == 200_000

  @pytest.mark.needs_stub(BALANCES)
  async def test_counts_only_the_registers_own_verifikat_and_their_stornos_never_a_manual_posting_on_the_account(self, session: AsyncSession) -> None:
    company = await configured_company(session)
    first = await book_adjustment(session, company, 200_000, 200_000)
    # A manual pågående-arbeten posting and another provision on 2290.
    await insert_posted_journal_entry(
      session,
      company,
      voucher_number=next(_voucher_numbers),
      entry_date=date(2026, 12, 31),
      lines=(Line("1620", debit_amount=70_000), Line("2290", credit_amount=70_000)),
    )
    assert await register_balances(session, company) == {"1620": 200_000, "3095": -200_000}
    storno_id = await storno(session, company, first)
    assert await register_balances(session, company) == {"1620": 0, "3095": 0}
    ids = (await session.execute(text("SELECT r.id FROM public.contract_revenue_entry_ids(:c) AS r(id)"), {"c": company.company_id})).scalars()
    assert sorted(ids, key=str) == sorted([first, storno_id], key=str)

  async def test_refuses_an_earlier_year_while_a_later_years_booking_stands_and_books_it_once_that_is_reversed(self, session: AsyncSession) -> None:
    company = await configured_company(session)
    y2027 = await insert_fiscal_period(session, company.user_id, company.company_id, name="2027", period_start=date(2027, 1, 1), period_end=date(2027, 12, 31))
    await run(session, "UPDATE fiscal_period_frameworks SET framework = 'k3' WHERE fiscal_period_id = :p", p=y2027)
    later = Seeded(company.user_id, company.company_id, y2027)
    later_entry = await insert_draft(session, later, [("1620", 300_000, 0), ("3095", 0, 300_000)], entry_date=date(2027, 12, 31))
    await commit(session, later, later_entry, booking(300_000))

    earlier = await insert_draft(session, company, [("1620", 100_000, 0), ("3095", 0, 100_000)])
    code, message = await refusal_of(session, commit(session, company, earlier, booking(100_000)))
    assert (code, "CONTRACT_REVENUE_LATER_YEAR_BOOKED" in message) == ("PT409", True)
    await storno(session, later, later_entry, date(2027, 12, 31))
    # A rättelse verifikat that replaced the later booking stands in its place.
    correction = await correction_of(session, later, later_entry, 280_000, date(2027, 12, 31))
    code, message = await refusal_of(session, commit(session, company, earlier, booking(100_000)))
    assert (code, "CONTRACT_REVENUE_LATER_YEAR_BOOKED" in message) == ("PT409", True)
    await storno(session, later, correction, date(2027, 12, 31))
    assert await commit(session, company, earlier, booking(100_000))

  async def test_refuses_a_year_not_reported_under_k3(self, session: AsyncSession) -> None:
    company = await seed_company(session)
    await insert_account(session, company, "3095", 0)
    await save_settings(session, company, "3095")
    entry_id = await insert_draft(session, company, [("1620", 1_000, 0), ("3095", 0, 1_000)])
    code, message = await refusal_of(session, commit(session, company, entry_id, booking(1_000)))
    assert code == "PT409"
    assert "CONTRACT_REVENUE_NOT_K3" in message

  async def test_refuses_another_method_or_account_than_the_saved_settings(self, session: AsyncSession) -> None:
    company = await configured_company(session)
    entry_id = await insert_draft(session, company, [("1620", 1_000, 0), ("3095", 0, 1_000)])
    for payload in (booking(1_000, method="fardigstallande"), booking(1_000, accounts={**ACCOUNTS, "revenueAdjustment": "3099"})):
      code, message = await refusal_of(session, commit(session, company, entry_id, payload))
      assert code == "PT409"
      assert "CONTRACT_REVENUE_STALE" in message

  async def test_refuses_a_line_outside_the_bookings_accounts_a_draft_on_another_day_and_a_malformed_booking(self, session: AsyncSession) -> None:
    company = await configured_company(session)
    other = await insert_draft(session, company, [("1620", 1_000, 0), ("1930", 0, 1_000)])
    assert (await refusal_of(session, commit(session, company, other, booking(1_000))))[0] == "23514"
    mid_year = await insert_draft(session, company, [("1620", 1_000, 0), ("3095", 0, 1_000)], entry_date=date(2026, 6, 30))
    assert (await refusal_of(session, commit(session, company, mid_year, booking(1_000))))[0] == "22023"
    draft = await insert_draft(session, company, [("1620", 1_000, 0), ("3095", 0, 1_000)])
    for payload in (booking(1_000, targets={}), booking(1_000, targets={"1930": 1_000}), booking(1_000, contracts="x")):
      assert (await refusal_of(session, commit(session, company, draft, payload)))[0] == "22023", json.dumps(payload)

  async def test_keeps_a_booking_immutable(self, session: AsyncSession) -> None:
    company = await configured_company(session)
    entry_id = await book_adjustment(session, company, 1_000, 1_000)
    for sql in (
      "UPDATE contract_revenue_bookings SET method = 'fardigstallande' WHERE journal_entry_id = :id",
      "DELETE FROM contract_revenue_bookings WHERE journal_entry_id = :id",
    ):
      async with refused(session) as refusal:
        await session.execute(text(sql), {"id": entry_id})
      assert refusal.sqlstate == "23514"


class TestRls:
  async def test_shows_a_company_only_its_own_uppdrag_and_settings(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    await insert_account(session, a, "3090", 0)
    await save_settings(session, a, "3090")
    contract_id = await insert_contract(session, a, "Ombyggnad", 1_000_000, 800_000)
    async with company_scope(session, b.user_id, b.company_id):
      assert (await seen_contracts(session, contract_id), await seen_settings(session, a.company_id)) == (0, 0)
    async with company_scope(session, a.user_id, a.company_id):
      assert (await seen_contracts(session, contract_id), await seen_settings(session, a.company_id)) == (1, 1)

  @pytest.mark.needs_stub(COMMIT)
  async def test_shows_a_company_only_its_own_bookings(self, session: AsyncSession) -> None:
    b = await seed_company(session)
    booked = await configured_company(session)
    await book_adjustment(session, booked, 1_000, 1_000)
    async with company_scope(session, b.user_id, b.company_id):
      assert await seen_bookings(session, booked.company_id) == 0
    async with company_scope(session, booked.user_id, booked.company_id):
      assert await seen_bookings(session, booked.company_id) == 1

  async def test_lets_a_viewer_read_but_not_write_the_settings_or_an_uppdrag(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    viewer = await member(session, a, "viewer")
    await insert_account(session, a, "3090", 0)
    await save_settings(session, a, "3090")
    contract_id = await insert_contract(session, a, "Tak", 500_000, 400_000)
    async with company_scope(session, viewer, a.company_id):
      assert await seen_contracts(session, contract_id) == 1
      for sql in (
        """
        INSERT INTO contract_revenue_contracts (company_id, user_id, name, figures_as_of, contract_value, expected_total_cost)
        VALUES (:c, :v, 'X', '2026-12-31', 100, 80)
        """,
        "UPDATE contract_revenue_contracts SET contract_value = 1 WHERE id = :id",
        # Accounted's policy filtered the viewer's DELETE to nothing; the writer-role trigger refuses it.
        "DELETE FROM contract_revenue_contracts WHERE id = :id",
        "INSERT INTO contract_revenue_settings (company_id, user_id, method, revenue_account) VALUES (:c, :v, 'successiv', '3990')",
        # The settings' UPDATE (accounted#111 test gap): a viewer changes nothing.
        "UPDATE contract_revenue_settings SET method = 'fardigstallande' WHERE company_id = :c",
        "DELETE FROM contract_revenue_settings WHERE company_id = :c",
      ):
        async with refused(session) as refusal:
          await session.execute(text(sql), {"c": a.company_id, "v": viewer, "id": contract_id})
        assert refusal.sqlstate == "42501", sql
    assert await scalar(session, "SELECT contract_value FROM contract_revenue_contracts WHERE id = :id", id=contract_id) == 500_000
    assert await scalar(session, "SELECT method FROM contract_revenue_settings WHERE company_id = :c", c=a.company_id) == "successiv"

  @pytest.mark.needs_stub(COMMIT)
  async def test_never_books_for_a_viewer(self, session: AsyncSession) -> None:
    # A booking is written only by commit_contract_revenue, and never for a viewer.
    booked = await configured_company(session)
    viewer = await member(session, booked, "viewer")
    draft = await insert_draft(session, booked, [("1620", 1_000, 0), ("3095", 0, 1_000)])
    async with company_scope(session, viewer, booked.company_id):
      code, _ = await refusal_of(session, commit(session, booked, draft, booking(1_000)))
    assert code == "42501"

  @behind_pin("db_objects", "function:caller_can_write_company", "the pin's caller_can_write_company refuses the invoicer too")
  async def test_lets_an_invoicer_write_nothing(self, session: AsyncSession) -> None:
    company = await configured_company(session)
    invoicer = await member(session, company, "invoicer")
    contract_id = await insert_contract(session, company, "Fasad", 300_000, 200_000)
    async with company_scope(session, invoicer, company.company_id):
      for sql in (
        """
        INSERT INTO contract_revenue_contracts (company_id, user_id, name, figures_as_of, contract_value, expected_total_cost)
        VALUES (:c, :v, 'X', '2026-12-31', 100, 80)
        """,
        "UPDATE contract_revenue_settings SET method = 'fardigstallande' WHERE company_id = :c",
        "DELETE FROM contract_revenue_settings WHERE company_id = :c",
      ):
        async with refused(session) as refusal:
          await session.execute(text(sql), {"c": company.company_id, "v": invoicer})
        assert refusal.sqlstate == "42501", sql
    assert await scalar(session, "SELECT method FROM contract_revenue_settings WHERE company_id = :c", c=company.company_id) == "successiv"
    assert await scalar(session, "SELECT count(*) FROM contract_revenue_contracts WHERE company_id = :c", c=company.company_id) == 1
    assert contract_id

  @pytest.mark.needs_stub(COMMIT)
  async def test_never_books_for_an_invoicer(self, session: AsyncSession) -> None:
    company = await configured_company(session)
    invoicer = await member(session, company, "invoicer")
    await book_adjustment(session, company, 1_000, 1_000)
    draft = await insert_draft(session, company, [("1620", 500, 0), ("3095", 0, 500)])
    async with company_scope(session, invoicer, company.company_id):
      code, _ = await refusal_of(session, commit(session, company, draft, booking(1_500)))
    assert code == "42501"

  async def test_lets_a_writing_member_save_the_settings_keep_the_uppdrag_and_stop_using_it(self, session: AsyncSession) -> None:
    company = await k3_company(session)
    await insert_account(session, company, "3095", 0)
    writer = await member(session, company, "member")
    async with company_scope(session, writer, company.company_id):
      await self._member_writes(session, company, writer, book=False)

  @pytest.mark.needs_stub(COMMIT)
  async def test_lets_a_writing_member_book_the_year(self, session: AsyncSession) -> None:
    company = await k3_company(session)
    await insert_account(session, company, "3095", 0)
    writer = await member(session, company, "member")
    # The member's draft, as the engine writes it before the commit.
    draft = await insert_draft(session, company, [("1620", 1_000, 0), ("3095", 0, 1_000)], user_id=writer)
    async with company_scope(session, writer, company.company_id):
      await self._member_writes(session, company, writer, book=True, draft=draft)

  @staticmethod
  async def _member_writes(session: AsyncSession, company: Seeded, writer: UUID, *, book: bool, draft: UUID | None = None) -> None:
    await run(
      session,
      "INSERT INTO contract_revenue_settings (company_id, user_id, method, revenue_account) VALUES (:c, :u, 'successiv', '3095')",
      c=company.company_id,
      u=writer,
    )
    await run(session, "UPDATE contract_revenue_settings SET method = 'fardigstallande' WHERE company_id = :c", c=company.company_id)
    await run(session, "UPDATE contract_revenue_settings SET method = 'successiv' WHERE company_id = :c", c=company.company_id)
    contract_id = await insert_contract(session, Seeded(writer, company.company_id, company.fiscal_period_id), "Tak", 500_000, 400_000)
    await run(session, "UPDATE contract_revenue_contracts SET costs_to_date = 100000 WHERE id = :id", id=contract_id)
    if book:
      assert draft is not None
      assert await commit(session, company, draft, booking(1_000)) > 0
      assert await scalar(session, "SELECT count(*) FROM contract_revenue_bookings WHERE journal_entry_id = :id", id=draft) == 1
    async with session.begin_nested():
      contract_deleted = (await session.execute(text("DELETE FROM contract_revenue_contracts WHERE id = :id RETURNING id"), {"id": contract_id})).all()
      settings_deleted = (
        await session.execute(text("DELETE FROM contract_revenue_settings WHERE company_id = :c RETURNING id"), {"c": company.company_id})
      ).all()
    assert (len(contract_deleted), len(settings_deleted)) == (1, 1)
