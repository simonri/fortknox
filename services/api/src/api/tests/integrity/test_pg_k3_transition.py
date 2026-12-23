"""Port of tests/pg/k3-transition.pg.test.ts (migration 20261031201101_k3_transition): the transition to K3 (BFNAR
2012:1 kap. 35).

- one transition per company, on one of its own fiscal years; it is committed only by commit_k3_transition;
- split_asset_at_k3_transition divides a plain asset at the transition date (35.18): the components hold its cost and
  the accumulated depreciation at the transition in their openings, stated the day before; the asset row follows as
  the projection; a split that does not hold those figures is refused;
- a split component's basis moves only with the split; the split is undone exactly while nothing is posted per
  component;
- no split before the transition is started, after depreciation posted from the transition date, of mark, of an asset
  acquired under K3, or once committed;
- commit_k3_transition posts a system voucher dated the transition date with balance sheet lines against the one
  equity account, the stated deferred tax change on 2240/1370, and marks the transition committed; a second commit is
  refused; a storno opens it again;
- it refuses a result account, another equity account, a deferred tax change other than stated, deferred tax under the
  35.27 relief, and own development (101x) on the voucher (35.16);
- a loss carried into the first K3 year needs its 29.29 reason, which the committed items keep;
- a committed transition keeps its year and relief; its note facts stay editable; it cannot be deleted;
- the transition year must be reported under K3 by its own framework row: a K2 year is refused at the start and at
  the commit.

The two RPCs are python_service: commit_k3_transition is bookkeeping's (api.bookkeeping.posting_rpc);
split_asset_at_k3_transition is assets' (api.assets.service).
A refusal of either RPC is an RpcError (or the database
error it surfaces) carrying the SQLSTATE and the message the TS matched.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.assets.service import commit_asset_depreciation, split_asset_at_k3_transition
from api.bookkeeping.posting_rpc import commit_k3_transition
from api.companies.scoping import company_scope
from api.tests.fixtures.pg import Seeded, insert_company_member, insert_fiscal_period, insert_user, refused, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@dataclass(frozen=True, slots=True)
class Company:
  user_id: UUID
  company_id: UUID
  fiscal_period_id: UUID
  previous_period_id: UUID

  @property
  def seeded(self) -> Seeded:
    return Seeded(self.user_id, self.company_id, self.fiscal_period_id)


async def run(session: AsyncSession, sql: str, **params: Any) -> None:
  await session.execute(text(sql), params)


async def company(session: AsyncSession) -> Company:
  """2025 under K2, 2026 the first K3 year (its own framework row)."""
  seed = await seed_company(session)
  previous = await insert_fiscal_period(session, seed.user_id, seed.company_id, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31))
  await run(session, "UPDATE companies SET accounting_framework = 'k3' WHERE id = :c", c=seed.company_id)
  await run(session, "UPDATE fiscal_period_frameworks SET framework = 'k3' WHERE fiscal_period_id = :fp", fp=seed.fiscal_period_id)
  return Company(seed.user_id, seed.company_id, seed.fiscal_period_id, previous)


async def insert_asset(
  session: AsyncSession,
  seed: Company,
  *,
  category: str = "building",
  acquired: date = date(2016, 1, 1),
  opening: int = 0,
  opening_date: date | None = None,
  life: int = 1000,
) -> UUID:
  asset_id = uuid4()
  land = category == "land"
  await run(
    session,
    """
    INSERT INTO assets (
      id, user_id, company_id, name, category, acquisition_date,
      acquisition_cost, salvage_value, useful_life_months,
      depreciation_method, bas_asset_account, bas_accumulated_account,
      bas_expense_account, opening_accumulated_depreciation, opening_depreciation_date
    ) VALUES (:id, :u, :c, 'Kontorshus', :category, :acquired, 1000000, 0, :life, 'linear',
              :asset_account, :accumulated_account, :expense_account, :opening, :opening_date)
    """,
    id=asset_id,
    u=seed.user_id,
    c=seed.company_id,
    category=category,
    acquired=acquired,
    life=0 if land else life,
    asset_account="1130" if land else "1110",
    accumulated_account="1118" if land else "1119",
    expense_account="7820" if land else "7821",
    opening=opening,
    opening_date=opening_date,
  )
  return asset_id


async def insert_draft(
  session: AsyncSession,
  seed: Company,
  lines: list[tuple[str, int, int]],
  *,
  source_type: str = "system",
  entry_date: date = date(2026, 1, 1),
  fiscal_period_id: UUID | None = None,
) -> UUID:
  entry_id = uuid4()
  await run(
    session,
    """
    INSERT INTO journal_entries (
      id, user_id, company_id, fiscal_period_id, voucher_number,
      voucher_series, entry_date, description, source_type, status
    ) VALUES (:id, :u, :c, :fp, 0, 'A', :d, 'Övergång till K3', :source_type, 'draft')
    """,
    id=entry_id,
    u=seed.user_id,
    c=seed.company_id,
    fp=fiscal_period_id or seed.fiscal_period_id,
    d=entry_date,
    source_type=source_type,
  )
  for account, debit, credit in lines:
    await run(
      session,
      "INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount) VALUES (:e, :a, :d, :c)",
      e=entry_id,
      a=account,
      d=debit,
      c=credit,
    )
  return entry_id


async def post_depreciation(
  session: AsyncSession,
  seed: Company,
  asset_id: UUID,
  amount: int,
  period_id: UUID,
  on: date,
  opening: tuple[int, date | None] = (108_000, date(2024, 12, 31)),
) -> UUID:
  entry_id = await insert_draft(session, seed, [("7821", amount, 0), ("1119", 0, amount)], source_type="year_end", fiscal_period_id=period_id, entry_date=on)
  await commit_asset_depreciation(session, seed.company_id, str(asset_id), str(entry_id), str(period_id), Decimal(amount), Decimal(opening[0]), opening[1])
  return entry_id


async def start_transition(session: AsyncSession, seed: Company) -> UUID:
  return await scalar(
    session, "INSERT INTO k3_transitions (company_id, fiscal_period_id) VALUES (:c, :fp) RETURNING id", c=seed.company_id, fp=seed.fiscal_period_id
  )


async def depreciated_building(session: AsyncSession, seed: Company) -> UUID:
  """A building with 108 000 written off before Accounted and 12 000 posted in 2025."""
  asset_id = await insert_asset(session, seed, opening=108_000, opening_date=date(2024, 12, 31))
  await post_depreciation(session, seed, asset_id, 12_000, seed.previous_period_id, date(2025, 12, 31))
  return asset_id


SPLIT: list[dict[str, Any]] = [
  {"name": "Stomme", "cost": 692_307.69, "useful_life_months": 1200, "salvage_value": 0, "opening_accumulated_depreciation": 92_307.69},
  {"name": "Tak", "cost": 207_692.31, "useful_life_months": 480, "salvage_value": 0, "opening_accumulated_depreciation": 27_692.31},
  {"name": "Mark", "cost": 100_000, "useful_life_months": None, "salvage_value": 0, "opening_accumulated_depreciation": 0},
]


async def split(session: AsyncSession, seed: Company, asset_id: UUID, components: list[dict[str, Any]] = SPLIT) -> None:
  await split_asset_at_k3_transition(session, seed.company_id, asset_id, components)


async def asset_row(session: AsyncSession, asset_id: UUID) -> dict[str, Any]:
  row = (
    await session.execute(
      text("""
        SELECT acquisition_cost, salvage_value, opening_accumulated_depreciation,
               to_char(opening_depreciation_date, 'YYYY-MM-DD') AS opening_depreciation_date, k3_components
          FROM assets WHERE id = :id
      """),
      {"id": asset_id},
    )
  ).mappings()
  return dict(row.one())


def building_item(deferred_tax: int) -> dict[str, Any]:
  return {
    "kind": "building",
    "label": "Kontorshus",
    "carrying_amount": 880_000,
    "tax_value": 780_000,
    "temporary_difference": 100_000,
    "tax_rate": 0.206,
    "deferred_tax": deferred_tax,
  }


async def commit(
  session: AsyncSession, seed: Company, entry_id: UUID | None, opening: int, change: int, items: list[dict[str, Any]], equity: str = "2091"
) -> dict[str, Any]:
  return await commit_k3_transition(session, seed.company_id, entry_id, equity, Decimal(opening), Decimal(change), items)


async def storno(session: AsyncSession, seed: Company, entry_id: UUID) -> None:
  storno_id = uuid4()
  async with session.begin_nested():
    await run(
      session,
      """
      INSERT INTO journal_entries
        (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series,
         entry_date, description, source_type, status, reverses_id)
      VALUES (:id, :u, :c, :fp, 900, 'A', '2026-12-31', 'Makulering', 'storno', 'draft', :original)
      """,
      id=storno_id,
      u=seed.user_id,
      c=seed.company_id,
      fp=seed.fiscal_period_id,
      original=entry_id,
    )
    await run(
      session,
      """
      INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount)
      SELECT :id, account_number, credit_amount, debit_amount FROM journal_entry_lines WHERE journal_entry_id = :original
      """,
      id=storno_id,
      original=entry_id,
    )
    await run(session, "UPDATE journal_entries SET status = 'posted' WHERE id = :id", id=storno_id)
  await run(session, "UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = :id", s=storno_id, id=entry_id)


class Refusal:
  """The RPC's refusal: an RpcError (code, message) or the database error it surfaces (sqlstate)."""

  def __init__(self, error: BaseException) -> None:
    orig = getattr(error, "orig", None)
    cause = getattr(orig, "__cause__", None) if orig is not None else None
    self.code = getattr(error, "code", None) or getattr(cause, "sqlstate", None)
    self.message = getattr(error, "message", None) or str(error)


async def refuses(session: AsyncSession, call: Any, code: str, message: str | None = None) -> None:
  """The call must be refused; it runs in a savepoint, so the test carries on after it."""
  with pytest.raises(Exception) as raised:
    async with session.begin_nested():
      await call
  refusal = Refusal(raised.value)
  assert refusal.code == code, refusal.message
  if message is not None:
    assert refusal.message == message


class TestK3Transitions:
  async def test_holds_one_transition_per_company_on_its_own_fiscal_year_committed_only_by_the_rpc(self, session: AsyncSession) -> None:
    seed = await company(session)
    other = await company(session)
    async with refused(session) as foreign_year:
      await run(session, "INSERT INTO k3_transitions (company_id, fiscal_period_id) VALUES (:c, :fp)", c=seed.company_id, fp=other.fiscal_period_id)
    assert foreign_year.sqlstate == "23514"
    async with refused(session) as committed:
      await run(
        session, "INSERT INTO k3_transitions (company_id, fiscal_period_id, committed_at) VALUES (:c, :fp, now())", c=seed.company_id, fp=seed.fiscal_period_id
      )
    assert committed.sqlstate == "23514"
    transition_id = await start_transition(session, seed)
    async with refused(session) as twice:
      await start_transition(session, seed)
    assert twice.sqlstate == "23505"
    async with refused(session) as mark_committed:
      await run(session, "UPDATE k3_transitions SET committed_at = now() WHERE id = :id", id=transition_id)
    assert mark_committed.sqlstate == "23514"
    async with refused(session) as relief:
      await run(session, "UPDATE k3_transitions SET relief_rules = ARRAY['35.27'] WHERE id = :id", id=transition_id)
    assert relief.sqlstate == "23514"


class TestSplitAssetAtK3Transition:
  async def test_divides_the_asset_at_the_transition(self, session: AsyncSession) -> None:
    # The components hold its cost and the accumulated depreciation.
    seed = await company(session)
    asset_id = await depreciated_building(session, seed)
    transition_id = await start_transition(session, seed)
    await split(session, seed, asset_id)

    components = (
      await session.execute(
        text("""
          SELECT name, cost, opening_accumulated_depreciation,
                 to_char(opening_depreciation_date, 'YYYY-MM-DD') AS opening_depreciation_date,
                 to_char(acquisition_date, 'YYYY-MM-DD') AS acquisition_date
            FROM asset_components WHERE asset_id = :a ORDER BY sort_order
        """),
        {"a": asset_id},
      )
    ).all()
    assert [(r.name, Decimal(r.cost), Decimal(r.opening_accumulated_depreciation), r.opening_depreciation_date) for r in components] == [
      ("Stomme", Decimal("692307.69"), Decimal("92307.69"), "2025-12-31"),
      ("Tak", Decimal("207692.31"), Decimal("27692.31"), "2025-12-31"),
      ("Mark", Decimal(100000), Decimal(0), None),
    ]
    assert all(r.acquisition_date == "2016-01-01" for r in components)

    asset = await asset_row(session, asset_id)
    assert Decimal(asset["acquisition_cost"]) == 1_000_000
    assert Decimal(asset["opening_accumulated_depreciation"]) == 120_000
    assert asset["opening_depreciation_date"] == "2025-12-31"

    splits = (
      await session.execute(
        text("""
          SELECT transition_id, to_char(split_date, 'YYYY-MM-DD') AS split_date, carried_accumulated,
                 original_opening, to_char(original_opening_date, 'YYYY-MM-DD') AS original_opening_date
            FROM asset_transition_splits WHERE asset_id = :a
        """),
        {"a": asset_id},
      )
    ).all()
    assert len(splits) == 1
    assert (splits[0].transition_id, splits[0].split_date, splits[0].original_opening_date) == (transition_id, "2026-01-01", "2024-12-31")
    assert Decimal(splits[0].carried_accumulated) == 120_000
    assert Decimal(splits[0].original_opening) == 108_000

  async def test_refuses_a_split_that_does_not_hold_the_assets_cost_and_accumulated_depreciation(self, session: AsyncSession) -> None:
    seed = await company(session)
    asset_id = await depreciated_building(session, seed)
    await start_transition(session, seed)
    short = [{**row, "opening_accumulated_depreciation": 80_307.69, "cost": 680_307.69} if index == 0 else row for index, row in enumerate(SPLIT)]
    await refuses(session, split(session, seed, asset_id, short), "PT409", "ASSET_COMPONENTS_CHANGED")

  async def test_moves_a_split_components_basis_only_with_the_split_and_undoes_the_split_exactly(self, session: AsyncSession) -> None:
    seed = await company(session)
    asset_id = await depreciated_building(session, seed)
    await start_transition(session, seed)
    await split(session, seed, asset_id)
    roof = await scalar(session, "SELECT id FROM asset_components WHERE asset_id = :a AND name = 'Tak'", a=asset_id)
    async with refused(session) as basis:
      await run(session, "UPDATE asset_components SET cost = cost + 1 WHERE id = :id", id=roof)
    assert basis.sqlstate == "PT409"
    async with refused(session) as removal:
      await run(session, "DELETE FROM asset_components WHERE id = :id", id=roof)
    assert removal.sqlstate == "PT409"
    # An estimate stays editable (K3 10.9-10.10).
    await run(session, "UPDATE asset_components SET useful_life_months = 420 WHERE id = :id", id=roof)

    # Made again with other lives, then undone.
    await split(session, seed, asset_id, [{**row, "useful_life_months": 360} if row["name"] == "Tak" else row for row in SPLIT])
    await split(session, seed, asset_id, [])
    asset = await asset_row(session, asset_id)
    assert Decimal(asset["opening_accumulated_depreciation"]) == 108_000
    assert asset["opening_depreciation_date"] == "2024-12-31"
    assert asset["k3_components"] is None
    assert await scalar(session, "SELECT count(*) FROM asset_components WHERE asset_id = :a", a=asset_id) == 0
    assert await scalar(session, "SELECT count(*) FROM asset_transition_splits WHERE asset_id = :a", a=asset_id) == 0

  async def test_refuses_before_the_start_after_depreciation_from_the_transition_date_mark_and_an_asset_acquired_under_k3(self, session: AsyncSession) -> None:
    seed = await company(session)
    asset_id = await depreciated_building(session, seed)
    await refuses(session, split(session, seed, asset_id), "PT409", "K3_TRANSITION_NOT_STARTED")
    await start_transition(session, seed)

    land = await insert_asset(session, seed, category="land")
    await refuses(session, split(session, seed, land), "PT409", "ASSET_NOT_SPLITTABLE")
    newer = await insert_asset(session, seed, acquired=date(2026, 3, 1))
    await refuses(session, split(session, seed, newer), "PT409", "ASSET_ACQUIRED_UNDER_K3")

    posted = await insert_asset(session, seed, opening=108_000, opening_date=date(2024, 12, 31))
    await post_depreciation(session, seed, posted, 12_000, seed.fiscal_period_id, date(2026, 12, 31))
    await refuses(session, split(session, seed, posted), "PT409", "LATER_DEPRECIATION_POSTED")

  # Not in Accounted's file: the refusals of the SQL its cases leave out.
  async def test_refuses_a_locked_year_a_lock_date_and_a_caller_who_may_not_write(self, session: AsyncSession) -> None:
    seed = await company(session)
    asset_id = await depreciated_building(session, seed)
    await start_transition(session, seed)

    viewer = await insert_user(session)
    await insert_company_member(session, seed.company_id, viewer, "viewer")
    async with company_scope(session, viewer, seed.company_id):
      await refuses(session, split(session, seed, asset_id), "42501")

    await run(
      session, "INSERT INTO company_settings (user_id, company_id, bookkeeping_locked_through) VALUES (:u, :c, '2026-01-01')", u=seed.user_id, c=seed.company_id
    )
    await refuses(session, split(session, seed, asset_id), "23514", "Bookkeeping is locked through 2026-01-01")
    await run(session, "UPDATE company_settings SET bookkeeping_locked_through = '2025-12-31' WHERE company_id = :c", c=seed.company_id)
    await run(session, "UPDATE fiscal_periods SET locked_at = now() WHERE id = :fp", fp=seed.fiscal_period_id)
    await refuses(session, split(session, seed, asset_id), "23514", "Cannot split at the K3 transition in a locked or closed fiscal period")
    await run(session, "UPDATE fiscal_periods SET locked_at = NULL WHERE id = :fp", fp=seed.fiscal_period_id)
    async with company_scope(session, seed.user_id, seed.company_id):
      await split(session, seed, asset_id)

  async def test_refuses_an_invalid_component_another_companys_asset_and_components_that_are_not_the_splits(self, session: AsyncSession) -> None:
    seed, other = await company(session), await company(session)
    asset_id = await depreciated_building(session, seed)
    await start_transition(session, seed)
    await refuses(session, split(session, seed, asset_id, [{**SPLIT[0], "name": "  "}]), "22023", "Invalid component")
    foreign = await insert_asset(session, other)
    await refuses(session, split(session, seed, foreign), "P0002", f"Asset not found: {foreign}")

    components = await insert_asset(session, seed)
    await run(
      session,
      """
      INSERT INTO asset_components (user_id, company_id, asset_id, name, cost, useful_life_months, salvage_value, acquisition_date)
      VALUES (:u, :c, :a, 'Stomme', 1000000, 1000, 0, '2016-01-01')
      """,
      u=seed.user_id,
      c=seed.company_id,
      a=components,
    )
    await refuses(session, split(session, seed, components), "PT409", "ASSET_HAS_COMPONENTS")

  async def test_keeps_a_split_whose_components_have_reached_the_books(self, session: AsyncSession) -> None:
    seed = await company(session)
    asset_id = await depreciated_building(session, seed)
    await start_transition(session, seed)
    await split(session, seed, asset_id)
    await run(
      session,
      """
      INSERT INTO asset_components (user_id, company_id, asset_id, name, cost, useful_life_months, salvage_value, acquisition_date)
      VALUES (:u, :c, :a, 'Hiss', 50000, 240, 0, '2026-02-01')
      """,
      u=seed.user_id,
      c=seed.company_id,
      a=asset_id,
    )
    await refuses(session, split(session, seed, asset_id, []), "PT409", "TRANSITION_SPLIT_IN_USE")
    assert await scalar(session, "SELECT count(*) FROM asset_components WHERE asset_id = :a", a=asset_id) == 4


class TestCommitK3Transition:
  async def test_posts_the_voucher_against_equity_on_the_transition_date_and_marks_the_transition_committed(self, session: AsyncSession) -> None:
    seed = await company(session)
    asset_id = await depreciated_building(session, seed)
    transition_id = await start_transition(session, seed)
    entry_id = await insert_draft(session, seed, [("2091", 20_600, 0), ("2240", 0, 20_600)])
    committed = await commit(session, seed, entry_id, 20_600, 20_600, [building_item(20_600)])
    assert committed["voucher_number"] > 0

    transition = (
      await session.execute(
        text("SELECT journal_entry_id, committed_at, opening_deferred_tax, deferred_tax_items FROM k3_transitions WHERE id = :id"), {"id": transition_id}
      )
    ).one()
    assert transition.journal_entry_id == entry_id
    assert transition.committed_at is not None
    assert Decimal(transition.opening_deferred_tax) == 20_600
    assert len(transition.deferred_tax_items) == 1

    # Committed: no second commit, no split, the year and relief stay; the notes do not.
    await refuses(session, commit(session, seed, None, 0, 0, []), "PT409", "K3_TRANSITION_COMMITTED")
    await refuses(session, split(session, seed, asset_id), "PT409", "K3_TRANSITION_COMMITTED")
    async with refused(session) as relief:
      await run(session, "UPDATE k3_transitions SET deferred_tax_relief = true WHERE id = :id", id=transition_id)
    assert relief.sqlstate == "PT409"
    await run(
      session,
      "UPDATE k3_transitions SET relief_rules = ARRAY['35.22'], changed_principles = 'Komponentavskrivning (K3 17.4)' WHERE id = :id",
      id=transition_id,
    )
    async with refused(session) as removal:
      await run(session, "DELETE FROM k3_transitions WHERE id = :id", id=transition_id)
    assert removal.sqlstate == "PT409"

    # A storno opens it again.
    await storno(session, seed, entry_id)
    assert await commit(session, seed, None, 0, 0, []) is not None

  async def test_refuses_a_result_account_another_equity_account_a_change_other_than_stated_and_deferred_tax_under_35_27(self, session: AsyncSession) -> None:
    seed = await company(session)
    transition_id = await start_transition(session, seed)
    to_result = await insert_draft(session, seed, [("8940", 20_600, 0), ("2240", 0, 20_600)])
    await refuses(session, commit(session, seed, to_result, 20_600, 20_600, [building_item(20_600)]), "23514")
    other_equity = await insert_draft(session, seed, [("2081", 20_600, 0), ("2240", 0, 20_600)])
    await refuses(session, commit(session, seed, other_equity, 20_600, 20_600, [building_item(20_600)]), "23514")
    wrong_change = await insert_draft(session, seed, [("2091", 10_000, 0), ("2240", 0, 10_000)])
    await refuses(session, commit(session, seed, wrong_change, 20_600, 20_600, [building_item(20_600)]), "23514")
    await refuses(session, commit(session, seed, None, 20_600, 0, [building_item(10_000)]), "23514")

    await run(session, "UPDATE k3_transitions SET deferred_tax_relief = true WHERE id = :id", id=transition_id)
    await refuses(session, commit(session, seed, None, 20_600, 0, [building_item(20_600)]), "23514")
    assert await commit(session, seed, None, 0, 0, []) is not None

  async def test_refuses_capitalising_expensed_development_at_the_transition_35_16(self, session: AsyncSession) -> None:
    seed = await company(session)
    await start_transition(session, seed)
    development = await insert_draft(session, seed, [("1010", 300_000, 0), ("2091", 0, 300_000)])
    await refuses(session, commit(session, seed, development, 0, 0, []), "23514")
    written = await insert_draft(session, seed, [("2091", 50_000, 0), ("1019", 0, 50_000)])
    await refuses(session, commit(session, seed, written, 0, 0, []), "23514")
    other = await insert_draft(session, seed, [("1090", 30_000, 0), ("2091", 0, 30_000)])
    assert await commit(session, seed, other, 0, 0, []) is not None

  async def test_wants_the_29_29_reason_for_a_loss_carried_into_the_first_k3_year_and_keeps_it(self, session: AsyncSession) -> None:
    seed = await company(session)
    await start_transition(session, seed)
    loss: dict[str, Any] = {
      "kind": "loss_carryforward",
      "label": "Underskottsavdrag",
      "carrying_amount": 0,
      "tax_value": 100_000,
      "temporary_difference": -100_000,
      "tax_rate": 0.206,
      "deferred_tax": -20_600,
    }
    draft = await insert_draft(session, seed, [("1370", 20_600, 0), ("2091", 0, 20_600)])
    await refuses(session, commit(session, seed, draft, -20_600, -20_600, [loss]), "22023")
    await commit(session, seed, draft, -20_600, -20_600, [{**loss, "reason": "Ny storkund ger överskott."}])
    items = await scalar(session, "SELECT deferred_tax_items FROM k3_transitions WHERE company_id = :c", c=seed.company_id)
    assert items[0]["reason"] == "Ny storkund ger överskott."


class TestTheTransitionYearsOwnFramework:
  # B1: companies.accounting_framework is the latest year's. A K2 year (2025 here, or a 2026 switched back to K2)
  # takes no transition.
  async def test_refuses_to_start_the_transition_on_a_k2_year(self, session: AsyncSession) -> None:
    seed = await company(session)
    async with refused(session, "K3_TRANSITION_NOT_K3") as k2:
      await run(session, "INSERT INTO k3_transitions (company_id, fiscal_period_id) VALUES (:c, :fp)", c=seed.company_id, fp=seed.previous_period_id)
    assert k2.sqlstate == "PT409"

  async def test_refuses_the_commit_once_the_year_is_no_longer_k3(self, session: AsyncSession) -> None:
    seed = await company(session)
    await start_transition(session, seed)
    await run(session, "UPDATE fiscal_period_frameworks SET framework = 'k2' WHERE fiscal_period_id = :fp", fp=seed.fiscal_period_id)
    await refuses(session, commit(session, seed, None, 0, 0, []), "PT409", "K3_TRANSITION_NOT_K3")
