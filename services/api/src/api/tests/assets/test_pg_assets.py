"""Port of tests/pg/assets.pg.test.ts: the assets and depreciation_schedules tables (migration 20260516120000 and
the later disposal VAT, jämkning and opening-depreciation migrations), against the kept SQL.

- enforce_asset_post_disposal_immutability blocks financial-field edits after disposal but lets notes/name through.
- The assets_disposal_atomic, disposal VAT and assets_opening_depreciation_check CHECKs.
- enforce_depreciation_schedule_immutability blocks edits after a journal entry has been linked.
- Company scoping. Accounted's RLS policies (company_id IN user_company_ids(), plus journal_entry_id IS NULL on the
  schedules DELETE) are, in Fortknox (PLAN 4.1 step 4, 4.2): the CompanyScoped hook for ORM reads and writes
  (api.companies.scoping.company_scope), the kept enforce_company_writer_role trigger for writes into another company
  ('row-level security: no write access', 42501), and the kept block_posted_depreciation_schedule_delete trigger for a
  posted schedule row. So "user CANNOT DELETE a posted schedule" is a 23514 refusal here where RLS filtered it to 0
  rows; the row survives either way. Accounted's withUserContext is `as_user`.

The two "upgrades the original preview constraint" cases re-ran migration 20260923134719's file. Fortknox squashes
migrations into the baseline, so they re-run the same DDL (bookkeeping.tests.03's precedent).

Runs in the test's session (api.tests.fixtures.pg conventions); the TS's beforeAll companies A and B are a fixture.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.companies.scoping import company_scope
from api.models.assets import Asset, DepreciationSchedule
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  as_user,
  insert_company,
  insert_company_member,
  insert_fiscal_period,
  insert_posted_journal_entry,
  insert_user,
  refused,
)
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# 20260923134719_enforce_opening_depreciation_salvage_cap.sql, without its PostgREST NOTIFY.
SALVAGE_CAP_MIGRATION = """
ALTER TABLE public.assets
  DROP CONSTRAINT assets_opening_depreciation_check,
  ADD CONSTRAINT assets_opening_depreciation_check CHECK (
    opening_accumulated_depreciation >= 0
    AND opening_accumulated_depreciation <= acquisition_cost - salvage_value
    AND (
      (opening_accumulated_depreciation = 0 AND opening_depreciation_date IS NULL)
      OR (opening_accumulated_depreciation > 0 AND opening_depreciation_date IS NOT NULL)
    )
    AND (opening_depreciation_date IS NULL OR opening_depreciation_date >= acquisition_date)
  );
"""

# The cost-only cap the original preview had already applied.
ORIGINAL_PREVIEW_CONSTRAINT = """
ALTER TABLE public.assets
  DROP CONSTRAINT assets_opening_depreciation_check,
  ADD CONSTRAINT assets_opening_depreciation_check CHECK (
    opening_accumulated_depreciation >= 0
    AND opening_accumulated_depreciation <= acquisition_cost
    AND (
      (opening_accumulated_depreciation = 0 AND opening_depreciation_date IS NULL)
      OR (opening_accumulated_depreciation > 0 AND opening_depreciation_date IS NOT NULL)
    )
    AND (opening_depreciation_date IS NULL OR opening_depreciation_date >= acquisition_date)
  )
"""


@dataclass(frozen=True, slots=True)
class Companies:
  a: Seeded
  b: Seeded


@pytest_asyncio.fixture
async def companies(session: AsyncSession) -> Companies:
  """Companies A and B, each with its owner and a 2025 fiscal period."""
  slots: list[Seeded] = []
  for _ in range(2):
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id)
    await insert_company_member(session, company_id, user_id, "owner")
    period = await insert_fiscal_period(session, user_id, company_id, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31))
    slots.append(Seeded(user_id, company_id, period))
  return Companies(*slots)


async def insert_asset(
  session: AsyncSession, owner: Seeded, *, disposed_at: str | None = None, disposed_proceeds: int | None = None, category: str = "equipment"
) -> UUID:
  asset_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO assets (id, user_id, company_id, name, category, acquisition_date, acquisition_cost, useful_life_months,
                          bas_asset_account, bas_accumulated_account, bas_expense_account, disposed_at, disposed_proceeds)
      VALUES (:id, :u, :c, 'Test Asset', :category, '2025-01-01', 60000, 60, '1220', '1229', '7832',
              CAST(CAST(:disposed_at AS text) AS date), :proceeds)
    """),
    {"id": asset_id, "u": owner.user_id, "c": owner.company_id, "category": category, "disposed_at": disposed_at, "proceeds": disposed_proceeds},
  )
  return asset_id


async def insert_depreciation_schedule(
  session: AsyncSession, owner: Seeded, asset_id: UUID, *, journal_entry_id: UUID | None = None, amount: int = 12_000
) -> UUID:
  schedule_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO depreciation_schedules (id, user_id, company_id, asset_id, fiscal_period_id, planned_depreciation, journal_entry_id, posted_at)
      VALUES (:id, :u, :c, :a, :fp, :amount, :je, CASE WHEN CAST(:je AS uuid) IS NOT NULL THEN now() END)
    """),
    {"id": schedule_id, "u": owner.user_id, "c": owner.company_id, "a": asset_id, "fp": owner.fiscal_period_id, "amount": amount, "je": journal_entry_id},
  )
  return schedule_id


async def insert_posted_entry(session: AsyncSession, owner: Seeded, voucher_number: int = 1) -> UUID:
  """A real posted journal entry a depreciation_schedule can FK-link to (the FK is ON DELETE RESTRICT)."""
  return await insert_posted_journal_entry(
    session,
    owner,
    voucher_number=voucher_number,
    entry_date=date(2025, 12, 31),
    description="Test",
    source_type="year_end",
    lines=(Line("7832", debit_amount=12000), Line("1229", credit_amount=12000)),
  )


async def asset_row(session: AsyncSession, asset_id: UUID, columns: str) -> dict[str, object]:
  return dict((await session.execute(text(f"SELECT {columns} FROM assets WHERE id = :id"), {"id": asset_id})).mappings().one())


async def update_asset(session: AsyncSession, asset_id: UUID, assignments: str) -> None:
  await session.execute(text(f"UPDATE assets SET {assignments} WHERE id = :id"), {"id": asset_id})


class TestAssetsImmutabilityAfterDisposal:
  async def test_allows_changing_notes_name_on_a_disposed_asset(self, session: AsyncSession, companies: Companies) -> None:
    asset_id = await insert_asset(session, companies.a, disposed_at="2025-12-31", disposed_proceeds=5_000)
    await update_asset(session, asset_id, "notes = 'updated', name = 'renamed'")
    assert await asset_row(session, asset_id, "notes, name") == {"notes": "updated", "name": "renamed"}

  async def test_blocks_acquisition_cost_edit_on_a_disposed_asset(self, session: AsyncSession, companies: Companies) -> None:
    asset_id = await insert_asset(session, companies.a, disposed_at="2025-12-31", disposed_proceeds=5_000)
    async with refused(session, "(?i)disposed asset"):
      await update_asset(session, asset_id, "acquisition_cost = 99999")

  async def test_blocks_useful_life_months_and_depreciation_method_edits_on_a_disposed_asset(self, session: AsyncSession, companies: Companies) -> None:
    asset_id = await insert_asset(session, companies.a, disposed_at="2025-12-31", disposed_proceeds=5_000)
    async with refused(session, "(?i)disposed asset"):
      await update_asset(session, asset_id, "useful_life_months = 120")
    async with refused(session, "(?i)disposed asset"):
      await update_asset(session, asset_id, "depreciation_method = 'declining_balance_30'")

  async def test_blocks_bas_account_edits_on_a_disposed_asset(self, session: AsyncSession, companies: Companies) -> None:
    asset_id = await insert_asset(session, companies.a, disposed_at="2025-12-31", disposed_proceeds=5_000)
    async with refused(session, "(?i)disposed asset"):
      await update_asset(session, asset_id, "bas_expense_account = '7831'")

  async def test_allows_the_same_edits_while_not_yet_disposed(self, session: AsyncSession, companies: Companies) -> None:
    asset_id = await insert_asset(session, companies.a)
    # acquisition_date is included because the asset-edit feature lets users correct it before depreciation is booked:
    # the immutability trigger must NOT block it on a non-disposed asset.
    await update_asset(session, asset_id, "acquisition_cost = 70000, useful_life_months = 72, acquisition_date = '2025-08-15', category = 'computer'")
    row = await asset_row(session, asset_id, "acquisition_cost, useful_life_months, acquisition_date::text AS acquisition_date, category")
    assert row == {"acquisition_cost": 70_000, "useful_life_months": 72, "acquisition_date": "2025-08-15", "category": "computer"}

  async def test_disposal_check_requires_both_disposed_at_and_disposed_proceeds(self, session: AsyncSession, companies: Companies) -> None:
    async with refused(session, "(?i)assets_disposal_atomic|check constraint"):
      await insert_asset(session, companies.a, disposed_at="2025-12-31", disposed_proceeds=None)


class TestDepreciationSchedulesImmutabilityAfterPosting:
  async def test_blocks_planned_depreciation_edits_once_a_journal_entry_is_linked(self, session: AsyncSession, companies: Companies) -> None:
    asset_id = await insert_asset(session, companies.a)
    entry_id = await insert_posted_entry(session, companies.a, 100)
    schedule_id = await insert_depreciation_schedule(session, companies.a, asset_id, journal_entry_id=entry_id)
    async with refused(session, "(?i)posted depreciation schedule"):
      await session.execute(text("UPDATE depreciation_schedules SET planned_depreciation = 99999 WHERE id = :id"), {"id": schedule_id})

  async def test_allows_planned_depreciation_edits_before_a_journal_entry_is_linked(self, session: AsyncSession, companies: Companies) -> None:
    asset_id = await insert_asset(session, companies.a)
    schedule_id = await insert_depreciation_schedule(session, companies.a, asset_id)
    await session.execute(text("UPDATE depreciation_schedules SET planned_depreciation = 8888 WHERE id = :id"), {"id": schedule_id})
    planned = (await session.execute(text("SELECT planned_depreciation FROM depreciation_schedules WHERE id = :id"), {"id": schedule_id})).scalar_one()
    assert planned == 8_888


class TestDepreciationSchedulesDeletePolicy:
  async def test_user_can_delete_a_draft_schedule_no_journal_entry_id(self, session: AsyncSession, companies: Companies) -> None:
    asset_id = await insert_asset(session, companies.a)
    schedule_id = await insert_depreciation_schedule(session, companies.a, asset_id)
    async with as_user(session, companies.a.user_id, companies.a.company_id):
      result = await session.execute(text("DELETE FROM depreciation_schedules WHERE id = :id RETURNING id"), {"id": schedule_id})
      assert len(result.all()) == 1

  async def test_user_cannot_delete_a_posted_schedule(self, session: AsyncSession, companies: Companies) -> None:
    # RLS filtered the posted row out of the DELETE (0 rows); here the kept BEFORE DELETE guard refuses it (23514).
    asset_id = await insert_asset(session, companies.a)
    entry_id = await insert_posted_entry(session, companies.a, 101)
    schedule_id = await insert_depreciation_schedule(session, companies.a, asset_id, journal_entry_id=entry_id)
    async with as_user(session, companies.a.user_id, companies.a.company_id):
      async with refused(session) as r:
        await session.execute(text("DELETE FROM depreciation_schedules WHERE id = :id RETURNING id"), {"id": schedule_id})
      assert r.sqlstate == "23514"
    # And the row still exists when checked as the trusted server path.
    remaining = (await session.execute(text("SELECT id FROM depreciation_schedules WHERE id = :id"), {"id": schedule_id})).all()
    assert len(remaining) == 1


class TestCrossCompanyIsolation:
  async def test_company_a_user_cannot_select_company_b_assets(self, session: AsyncSession, companies: Companies) -> None:
    b_asset_id = await insert_asset(session, companies.b)
    async with company_scope(session, companies.a.user_id, companies.a.company_id):
      visible = (await session.execute(select(Asset.id).where(Asset.id == b_asset_id))).all()
    assert visible == []

  async def test_company_a_user_can_select_their_own_assets(self, session: AsyncSession, companies: Companies) -> None:
    a_asset_id = await insert_asset(session, companies.a)
    async with company_scope(session, companies.a.user_id, companies.a.company_id):
      visible = (await session.execute(select(Asset.id).where(Asset.id == a_asset_id))).all()
    assert len(visible) == 1

  async def test_company_a_user_cannot_insert_a_depreciation_schedule_into_company_b(self, session: AsyncSession, companies: Companies) -> None:
    b_asset_id = await insert_asset(session, companies.b)
    async with as_user(session, companies.a.user_id, companies.a.company_id):
      async with refused(session, "(?i)row-level security|new row violates"):
        await session.execute(
          text("""
            INSERT INTO depreciation_schedules (user_id, company_id, asset_id, fiscal_period_id, planned_depreciation)
            VALUES (:u, :c, :a, :fp, 1000)
          """),
          {"u": companies.a.user_id, "c": companies.b.company_id, "a": b_asset_id, "fp": companies.b.fiscal_period_id},
        )

  # Added in the port: the policy verbs Accounted's cases left implicit (assets_insert, assets_delete and the
  # depreciation_schedules select/update/delete company halves), so each policy row names a test.

  async def test_company_a_user_cannot_insert_an_asset_into_company_b(self, session: AsyncSession, companies: Companies) -> None:
    async with as_user(session, companies.a.user_id, companies.a.company_id):
      async with refused(session, "(?i)row-level security") as r:
        await insert_asset(session, Seeded(companies.a.user_id, companies.b.company_id, companies.b.fiscal_period_id))
    assert r.sqlstate == "42501"

  async def test_company_a_user_cannot_delete_company_b_assets(self, session: AsyncSession, companies: Companies) -> None:
    b_asset_id = await insert_asset(session, companies.b)
    async with company_scope(session, companies.a.user_id, companies.a.company_id):
      result = await session.execute(delete(Asset).where(Asset.id == b_asset_id).execution_options(synchronize_session=False))
      assert result.rowcount == 0  # type: ignore[attr-defined]
    assert (await session.execute(text("SELECT 1 FROM assets WHERE id = :id"), {"id": b_asset_id})).first() is not None

  async def test_company_a_user_cannot_read_update_or_delete_company_b_depreciation_schedules(self, session: AsyncSession, companies: Companies) -> None:
    b_asset_id = await insert_asset(session, companies.b)
    schedule_id = await insert_depreciation_schedule(session, companies.b, b_asset_id)
    async with company_scope(session, companies.a.user_id, companies.a.company_id):
      assert (await session.execute(select(DepreciationSchedule.id).where(DepreciationSchedule.id == schedule_id))).all() == []
      updated = await session.execute(
        update(DepreciationSchedule)
        .where(DepreciationSchedule.id == schedule_id)
        .values(planned_depreciation=Decimal(1))
        .execution_options(synchronize_session=False)
      )
      deleted = await session.execute(delete(DepreciationSchedule).where(DepreciationSchedule.id == schedule_id).execution_options(synchronize_session=False))
      assert (updated.rowcount, deleted.rowcount) == (0, 0)  # type: ignore[attr-defined]
    async with company_scope(session, companies.b.user_id, companies.b.company_id):
      own = (await session.execute(select(DepreciationSchedule.planned_depreciation).where(DepreciationSchedule.id == schedule_id))).scalars().all()
    assert own == [12_000]


class TestDisposalVatAndJamkningConstraints:
  # The columns are populated by disposeAsset() after the journal entry posts; these cover the CHECK constraints
  # directly so future schema changes can't loosen them unnoticed.

  async def test_accepts_a_disposed_vat_treatment_from_the_allowed_enum(self, session: AsyncSession, companies: Companies) -> None:
    # Disposal attributes are written in the same UPDATE that transitions the asset to disposed: once disposed_at is
    # set, the post-disposal immutability trigger freezes them.
    asset_id = await insert_asset(session, companies.a)
    await update_asset(
      session, asset_id, "disposed_at = '2025-12-31', disposed_proceeds = 100000, disposed_proceeds_vat = 20000, disposed_vat_treatment = 'standard_25'"
    )
    row = await asset_row(session, asset_id, "disposed_proceeds_vat, disposed_vat_treatment")
    assert row == {"disposed_proceeds_vat": 20_000, "disposed_vat_treatment": "standard_25"}

  async def test_rejects_a_disposed_vat_treatment_outside_the_enum(self, session: AsyncSession, companies: Companies) -> None:
    asset_id = await insert_asset(session, companies.a)
    async with refused(session, "(?i)check"):
      await update_asset(session, asset_id, "disposed_at = '2025-12-31', disposed_proceeds = 100000, disposed_vat_treatment = 'reduced_999'")

  async def test_rejects_disposed_proceeds_vat_above_zero_without_a_disposed_vat_treatment(self, session: AsyncSession, companies: Companies) -> None:
    asset_id = await insert_asset(session, companies.a)
    # Treatment NULL + VAT > 0 must violate the consistency CHECK.
    async with refused(session, "(?i)check|consistency"):
      await update_asset(
        session, asset_id, "disposed_at = '2025-12-31', disposed_proceeds = 100000, disposed_proceeds_vat = 20000, disposed_vat_treatment = NULL"
      )

  async def test_freezes_disposal_attributes_once_the_asset_is_disposed(self, session: AsyncSession, companies: Companies) -> None:
    asset_id = await insert_asset(session, companies.a, disposed_at="2025-12-31", disposed_proceeds=100_000)
    async with refused(session, "(?i)disposed asset"):
      await update_asset(session, asset_id, "disposed_proceeds_vat = 20000, disposed_vat_treatment = 'standard_25'")

  async def test_accepts_zero_vat_with_null_treatment_legacy_non_vat_disposal(self, session: AsyncSession, companies: Companies) -> None:
    asset_id = await insert_asset(session, companies.a, disposed_at="2025-12-31", disposed_proceeds=50_000)
    # Default values from the migration: should already pass on insert.
    row = await asset_row(session, asset_id, "disposed_proceeds_vat, disposed_vat_treatment")
    assert row == {"disposed_proceeds_vat": 0, "disposed_vat_treatment": None}

  async def test_persists_jamkning_audit_metadata_on_the_row(self, session: AsyncSession, companies: Companies) -> None:
    asset_id = await insert_asset(session, companies.a)
    await update_asset(
      session,
      asset_id,
      "disposed_at = '2025-12-31', disposed_proceeds = 60000, jamkning_amount = 8000, jamkning_remaining_months = 24,"
      + " jamkning_total_months = 60, jamkning_original_input_vat = 20000",
    )
    row = await asset_row(session, asset_id, "jamkning_amount, jamkning_remaining_months, jamkning_total_months, jamkning_original_input_vat")
    assert row == {"jamkning_amount": 8_000, "jamkning_remaining_months": 24, "jamkning_total_months": 60, "jamkning_original_input_vat": 20_000}


OPENING_CHECK = "assets_opening_depreciation_check"


class TestOpeningAccumulatedDepreciation:
  @pytest.mark.parametrize("amount", [Decimal("50000"), Decimal("50000.01")])
  async def test_upgrades_the_original_preview_constraint_with_opening_amount(self, session: AsyncSession, companies: Companies, amount: Decimal) -> None:
    asset_id = await insert_asset(session, companies.a)
    # The TS's own transaction, rolled back at the end: a savepoint here.
    upgrade = await session.begin_nested()
    try:
      # Reproduce the cost-only cap already applied to the original preview.
      await session.execute(text(ORIGINAL_PREVIEW_CONSTRAINT))
      await session.execute(
        text("UPDATE assets SET salvage_value = 10000, opening_accumulated_depreciation = :amount, opening_depreciation_date = '2025-12-31' WHERE id = :id"),
        {"id": asset_id, "amount": amount},
      )
      if amount > 50000:
        # Refuse inconsistent historical input instead of rewriting money.
        async with refused(session, OPENING_CHECK):
          await session.execute(text(SALVAGE_CAP_MIGRATION))
      else:
        await session.execute(text(SALVAGE_CAP_MIGRATION))
        opening = await asset_row(session, asset_id, "opening_accumulated_depreciation")
        assert opening["opening_accumulated_depreciation"] == amount
        async with refused(session, OPENING_CHECK):
          await update_asset(session, asset_id, "opening_accumulated_depreciation = 50000.01")
    finally:
      await upgrade.rollback()

  async def test_stores_a_valid_opening_pair_and_defaults_to_0_null(self, session: AsyncSession, companies: Companies) -> None:
    asset_id = await insert_asset(session, companies.a)
    before = await asset_row(session, asset_id, "opening_accumulated_depreciation, opening_depreciation_date")
    assert before == {"opening_accumulated_depreciation": 0, "opening_depreciation_date": None}

    await update_asset(session, asset_id, "opening_accumulated_depreciation = 24000.55, opening_depreciation_date = '2026-12-31'")
    row = await asset_row(session, asset_id, "opening_accumulated_depreciation::text AS amount, opening_depreciation_date::text AS date")
    assert row == {"amount": "24000.55", "date": "2026-12-31"}

  @pytest.mark.parametrize(
    "values",
    [
      pytest.param("60000.01, '2026-12-31'", id="above the acquisition cost"),
      pytest.param("-1, '2026-12-31'", id="negative"),
      pytest.param("1000, NULL", id="without a date"),
      pytest.param("0, '2026-12-31'", id="with a date but no amount"),
      pytest.param("1000, '2024-12-31'", id="dated before the acquisition"),
    ],
  )
  async def test_check_rejects_an_opening_pair(self, session: AsyncSession, companies: Companies, values: str) -> None:
    asset_id = await insert_asset(session, companies.a)
    async with refused(session, OPENING_CHECK):
      await update_asset(session, asset_id, f"(opening_accumulated_depreciation, opening_depreciation_date) = ({values})")

  async def test_check_rejects_lowering_the_cost_below_a_stored_opening_amount(self, session: AsyncSession, companies: Companies) -> None:
    asset_id = await insert_asset(session, companies.a)
    await update_asset(session, asset_id, "opening_accumulated_depreciation = 30000, opening_depreciation_date = '2026-12-31'")
    async with refused(session, OPENING_CHECK):
      await update_asset(session, asset_id, "acquisition_cost = 29999")

  async def test_check_caps_the_opening_amount_at_the_cost_less_the_salvage_value(self, session: AsyncSession, companies: Companies) -> None:
    asset_id = await insert_asset(session, companies.a)
    await update_asset(session, asset_id, "salvage_value = 10000, opening_accumulated_depreciation = 50000, opening_depreciation_date = '2026-12-31'")
    async with refused(session, OPENING_CHECK):
      await update_asset(session, asset_id, "opening_accumulated_depreciation = 50000.01")
    async with refused(session, OPENING_CHECK):
      await update_asset(session, asset_id, "salvage_value = 10000.01")

  async def test_freezes_the_opening_pair_once_the_asset_is_disposed(self, session: AsyncSession, companies: Companies) -> None:
    asset_id = await insert_asset(session, companies.a, disposed_at="2025-12-31", disposed_proceeds=0)
    async with refused(session, "(?i)disposed asset"):
      await update_asset(session, asset_id, "opening_accumulated_depreciation = 12000, opening_depreciation_date = '2025-06-30'")

  async def test_company_b_cannot_set_the_opening_amount_on_company_a_assets(self, session: AsyncSession, companies: Companies) -> None:
    asset_id = await insert_asset(session, companies.a)
    async with company_scope(session, companies.b.user_id, companies.b.company_id):
      result = await session.execute(
        update(Asset)
        .where(Asset.id == asset_id)
        .values(opening_accumulated_depreciation=Decimal(1000), opening_depreciation_date=date(2025, 6, 30))
        .execution_options(synchronize_session=False)
      )
      assert result.rowcount == 0  # type: ignore[attr-defined]
