"""Port of tests/pg/deferred-tax.pg.test.ts (migration 20261031200501_deferred_tax): uppskjuten skatt in a K3 legal
entity (BFNAR 2012:1 kap. 29).

- commit_deferred_tax posts a year_end voucher on 8940/2240/1370 dated the balansdag and records the items with it;
- it refuses another account on the voucher, a net change other than the stated one, items that do not sum to the
  closing, a malformed item, a second posting for the year while the first stands, and a closed year;
- a storno lets the year be posted again;
- a posted voucher with no items (closing deferred tax zero) still counts as the year's posting;
- the items are immutable;
- a loss recognised needs its reason (29.29) in the assessment, and the reason is copied onto the posted item, which
  keeps it when the assessment changes;
- only a year reported under K3 (its fiscal_period_frameworks row, not the company's latest framework) takes deferred tax.

commit_deferred_tax is python_service: api.bookkeeping.posting_rpc. TestTenancy is the access half the tables' RLS
policies carried (PLAN 4.2).
"""

from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping.posting_rpc import commit_deferred_tax
from api.companies.scoping import company_scope
from api.models.tax import DeferredTaxAssessment, DeferredTaxItem
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  entry_status,
  insert_company_member,
  insert_draft_journal_entry,
  insert_fiscal_period,
  insert_lines,
  insert_posted_journal_entry,
  insert_user,
  refused,
  scalar,
  seed_company,
)
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

REASON = "Avtal med ny storkund från januari ger överskott de närmaste åren."
Y2026 = date(2026, 12, 31)


async def run(session: AsyncSession, sql: str, **params: Any) -> None:
  await session.execute(text(sql), params)


async def set_k3(session: AsyncSession, seed: Seeded, fiscal_period_id: UUID | None = None) -> None:
  """The year reported under K3, as the company (its latest framework)."""
  await run(session, "UPDATE companies SET accounting_framework = 'k3' WHERE id = :c", c=seed.company_id)
  await run(session, "UPDATE fiscal_period_frameworks SET framework = 'k3' WHERE fiscal_period_id = :fp", fp=fiscal_period_id or seed.fiscal_period_id)


async def k3_seed(session: AsyncSession, *, is_closed: bool = False) -> Seeded:
  seed = await seed_company(session, is_closed=is_closed)
  await set_k3(session, seed)
  return seed


async def insert_draft(session: AsyncSession, seed: Seeded, *lines: Line, entry_date: date = Y2026) -> UUID:
  entry_id = await insert_draft_journal_entry(session, seed, entry_date=entry_date, description="Uppskjuten skatt", source_type="year_end")
  await insert_lines(session, entry_id, lines)
  return entry_id


async def asset_draft(session: AsyncSession, seed: Seeded, amount: int, entry_date: date = Y2026) -> UUID:
  return await insert_draft(session, seed, Line("1370", amount, 0), Line("8940", 0, amount), entry_date=entry_date)


def loss_item(deferred_tax: int) -> dict[str, Any]:
  """A recognised loss carried forward: its deferred tax asset is negative here."""
  return {
    "kind": "loss_carryforward",
    "label": "Underskottsavdrag",
    "carrying_amount": 0,
    "tax_value": 100_000,
    "temporary_difference": -100_000,
    "tax_rate": 0.206,
    "deferred_tax": deferred_tax,
    "reason": REASON,
  }


async def commit(session: AsyncSession, seed: Seeded, entry_id: UUID, closing: int, change: int, items: list[dict[str, Any]]) -> dict[str, Any]:
  return await commit_deferred_tax(
    session, seed.company_id, entry_id, seed.fiscal_period_id, {"closing": Decimal(closing), "change": Decimal(change), "items": items}
  )


async def refuses(
  session: AsyncSession,
  seed: Seeded,
  entry_id: UUID,
  closing: int,
  change: int,
  items: list[dict[str, Any]],
  code: str | None = None,
  message: str | None = None,
) -> None:
  """commit_deferred_tax must refuse, with an RpcError or a database error; in a savepoint, so the test carries on."""
  with pytest.raises(Exception) as raised:
    async with session.begin_nested():
      await commit(session, seed, entry_id, closing, change, items)
  error = raised.value
  cause = getattr(getattr(error, "orig", None), "__cause__", None)
  actual = getattr(error, "code", None) or getattr(cause, "sqlstate", None)
  assert actual is not None, error
  if code is not None:
    assert actual == code, error
  if message is not None:
    assert getattr(error, "message", None) == message


async def storno(session: AsyncSession, seed: Seeded, entry_id: UUID, *lines: Line) -> None:
  storno_id = await insert_posted_journal_entry(
    session, seed, voucher_number=900, lines=lines, entry_date=Y2026, description="Makulering", source_type="storno", reverses_id=entry_id
  )
  await run(session, "UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = :id", s=storno_id, id=entry_id)


async def count_items(session: AsyncSession, seed: Seeded) -> int:
  return await scalar(session, "SELECT count(*) FROM deferred_tax_items WHERE fiscal_period_id = :fp", fp=seed.fiscal_period_id)


class TestCommitDeferredTax:
  async def test_posts_the_years_change_and_records_the_items(self, session: AsyncSession) -> None:
    seed = await k3_seed(session)
    # A recognised loss of 100 000 kr: an asset of 20 600 kr (-20 600 as a liability).
    entry_id = await asset_draft(session, seed, 20_600)
    committed = await commit(session, seed, entry_id, -20_600, -20_600, [loss_item(-20_600)])
    assert committed["voucher_number"] > 0

    items = await session.execute(
      text("SELECT kind, deferred_tax, journal_entry_id FROM deferred_tax_items WHERE fiscal_period_id = :fp"), {"fp": seed.fiscal_period_id}
    )
    assert [tuple(row) for row in items] == [("loss_carryforward", Decimal("-20600.00"), entry_id)]
    assert (await entry_status(session, entry_id))[0] == "posted"

  async def test_refuses_another_account_a_wrong_change_and_items_that_do_not_sum_to_the_closing(self, session: AsyncSession) -> None:
    seed = await k3_seed(session)
    other = await insert_draft(session, seed, Line("1370", 20_600, 0), Line("8910", 0, 20_600))
    await refuses(session, seed, other, -20_600, -20_600, [loss_item(-20_600)], "23514")

    draft = await asset_draft(session, seed, 20_600)
    await refuses(session, seed, draft, -20_600, -10_000, [loss_item(-20_600)], "23514")
    await refuses(session, seed, draft, -20_600, -20_600, [loss_item(-10_000)], "23514")
    await refuses(session, seed, draft, -20_600, -20_600, [{**loss_item(-20_600), "kind": "reserves"}], "22023")

  async def test_wants_a_year_end_draft_dated_the_balansdag(self, session: AsyncSession) -> None:
    seed = await k3_seed(session)
    mid_year = await asset_draft(session, seed, 20_600, date(2026, 6, 30))
    await refuses(session, seed, mid_year, -20_600, -20_600, [loss_item(-20_600)], "22023")

  async def test_posts_once_per_year_until_the_voucher_is_reversed(self, session: AsyncSession) -> None:
    seed = await k3_seed(session)
    first = await asset_draft(session, seed, 20_600)
    await commit(session, seed, first, -20_600, -20_600, [loss_item(-20_600)])

    second = await asset_draft(session, seed, 1_000)
    await refuses(session, seed, second, -21_600, -1_000, [loss_item(-21_600)], "PT409", "DEFERRED_TAX_ALREADY_POSTED")

    await storno(session, seed, first, Line("1370", 0, 20_600), Line("8940", 20_600, 0))
    again = await asset_draft(session, seed, 21_600)
    assert await commit(session, seed, again, -21_600, -21_600, [loss_item(-21_600)])

  async def test_counts_a_posting_with_no_items_as_the_years_posting(self, session: AsyncSession) -> None:
    seed = await k3_seed(session)
    # The year's closing deferred tax is zero: the voucher takes a liability the ledger held back through 8940 and
    # records no item.
    reversal = await insert_draft(session, seed, Line("2240", 5_000, 0), Line("8940", 0, 5_000))
    await commit(session, seed, reversal, 0, -5_000, [])
    assert await count_items(session, seed) == 0

    second = await asset_draft(session, seed, 20_600)
    await refuses(session, seed, second, -20_600, -20_600, [loss_item(-20_600)], "PT409", "DEFERRED_TAX_ALREADY_POSTED")

    await storno(session, seed, reversal, Line("2240", 0, 5_000), Line("8940", 5_000, 0))
    assert await commit(session, seed, second, -20_600, -20_600, [loss_item(-20_600)])

  async def test_keeps_the_29_29_reason_on_the_posted_item_and_refuses_a_loss_without_one(self, session: AsyncSession) -> None:
    seed = await k3_seed(session)
    await run(
      session,
      "INSERT INTO deferred_tax_assessments (company_id, fiscal_period_id, loss_recognised, loss_reason) VALUES (:c, :fp, true, :reason)",
      c=seed.company_id,
      fp=seed.fiscal_period_id,
      reason=REASON,
    )
    draft = await asset_draft(session, seed, 20_600)
    without_reason = {key: value for key, value in loss_item(-20_600).items() if key != "reason"}
    await refuses(session, seed, draft, -20_600, -20_600, [without_reason], "22023")
    await refuses(session, seed, draft, -20_600, -20_600, [{**without_reason, "reason": "   "}], "22023")

    await commit(session, seed, draft, -20_600, -20_600, [loss_item(-20_600)])
    # The assessment stays editable while the year is open; the item does not follow.
    await run(session, "UPDATE deferred_tax_assessments SET loss_reason = 'Ändrad bedömning' WHERE fiscal_period_id = :fp", fp=seed.fiscal_period_id)
    assert await scalar(session, "SELECT reason FROM deferred_tax_items WHERE journal_entry_id = :e", e=draft) == REASON
    async with refused(session) as refusal:
      await run(session, "UPDATE deferred_tax_items SET reason = 'Ändrad' WHERE journal_entry_id = :e", e=draft)
    assert refusal.sqlstate == "23514"

  async def test_refuses_a_k2_year_whose_next_year_is_k3_and_posts_in_the_k3_year(self, session: AsyncSession) -> None:
    # B1: the company column holds the latest year's framework. With 2027 elected K3, the open 2026 year is still K2 and
    # takes no deferred tax; 2027 does.
    seed = await seed_company(session)
    y2027 = await insert_fiscal_period(
      session, seed.user_id, seed.company_id, name="2027", period_start=date(2027, 1, 1), period_end=date(2027, 12, 31)
    )
    await set_k3(session, seed, y2027)

    k2_year = await asset_draft(session, seed, 20_600)
    await refuses(session, seed, k2_year, -20_600, -20_600, [loss_item(-20_600)], "PT409", "DEFERRED_TAX_NOT_APPLICABLE")

    next_year = replace(seed, fiscal_period_id=y2027)
    k3_year = await asset_draft(session, next_year, 20_600, date(2027, 12, 31))
    assert await commit(session, next_year, k3_year, -20_600, -20_600, [loss_item(-20_600)])

  async def test_refuses_a_closed_year(self, session: AsyncSession) -> None:
    seed = await k3_seed(session, is_closed=True)
    # A closed year refuses the draft itself or the commit; nothing posts.
    draft: UUID | None = None
    try:
      async with session.begin_nested():
        draft = await asset_draft(session, seed, 20_600)
    except DBAPIError:
      draft = None
    if draft:
      await refuses(session, seed, draft, -20_600, -20_600, [loss_item(-20_600)])
    assert await count_items(session, seed) == 0

  async def test_keeps_the_items_immutable(self, session: AsyncSession) -> None:
    seed = await k3_seed(session)
    entry_id = await asset_draft(session, seed, 20_600)
    await commit(session, seed, entry_id, -20_600, -20_600, [loss_item(-20_600)])
    for statement in (
      "UPDATE deferred_tax_items SET deferred_tax = 0 WHERE journal_entry_id = :e",
      "DELETE FROM deferred_tax_items WHERE journal_entry_id = :e",
    ):
      async with refused(session) as refusal:
        await run(session, statement, e=entry_id)
      assert refusal.sqlstate == "23514"


class TestDeferredTaxAssessments:
  async def test_needs_a_reason_to_recognise_a_loss_carried_forward(self, session: AsyncSession) -> None:
    seed = await k3_seed(session)
    ids = {"c": seed.company_id, "fp": seed.fiscal_period_id}
    async with refused(session) as no_reason:
      await run(session, "INSERT INTO deferred_tax_assessments (company_id, fiscal_period_id, loss_recognised) VALUES (:c, :fp, true)", **ids)
    assert no_reason.sqlstate == "23514"
    await run(
      session,
      "INSERT INTO deferred_tax_assessments (company_id, fiscal_period_id, loss_recognised, loss_reason) VALUES (:c, :fp, true, :reason)",
      **ids,
      reason=REASON,
    )
    async with refused(session) as second:
      await run(session, "INSERT INTO deferred_tax_assessments (company_id, fiscal_period_id) VALUES (:c, :fp)", **ids)
    assert second.sqlstate == "23505"


class TestTenancy:
  """The policies' access rules: members read, writing members write the assessment, strangers get nothing."""

  async def test_members_read_and_only_writing_members_write(self, session: AsyncSession) -> None:
    seed = await k3_seed(session)
    entry_id = await asset_draft(session, seed, 20_600)
    await commit(session, seed, entry_id, -20_600, -20_600, [loss_item(-20_600)])
    viewer = await insert_user(session)
    await insert_company_member(session, seed.company_id, viewer, "viewer")
    other = await seed_company(session)
    insert = "INSERT INTO deferred_tax_assessments (company_id, fiscal_period_id) VALUES (:c, :fp)"
    ids = {"c": seed.company_id, "fp": seed.fiscal_period_id}

    for user_id, company_id in ((viewer, seed.company_id), (other.user_id, other.company_id)):
      async with company_scope(session, user_id, company_id):
        async with refused(session) as refusal:
          await run(session, insert, **ids)
        assert refusal.sqlstate == "42501"

    change = update(DeferredTaxAssessment).values(loss_reason="ändrad")
    async with company_scope(session, seed.user_id, seed.company_id):
      await run(session, insert, **ids)
      assert (await session.execute(change)).rowcount == 1  # type: ignore[attr-defined]

    async def visible(user_id: UUID, company_id: UUID) -> tuple[int, int]:
      async with company_scope(session, user_id, company_id):
        assessments = (await session.execute(select(DeferredTaxAssessment.id))).all()
        return len(assessments), len((await session.execute(select(DeferredTaxItem.id))).all())

    assert await visible(viewer, seed.company_id) == (1, 1)
    assert await visible(other.user_id, other.company_id) == (0, 0)
    async with company_scope(session, viewer, seed.company_id):
      async with refused(session) as refusal:
        await session.execute(change)
      assert refusal.sqlstate == "42501"
    async with company_scope(session, other.user_id, other.company_id):
      assert (await session.execute(change)).rowcount == 0  # type: ignore[attr-defined]
