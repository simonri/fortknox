"""commitAssetDisposal (api.bookkeeping.engine) and the commit_asset_disposal RPC it calls (api.bookkeeping.journal_rpc,
ported by bookkeeping.api.05), against the real database.

Accounted's own cases for the RPC live in src/lib/bokslut/assets/__tests__/asset-disposal.pg.test.ts (closing.api.03,
whose port will run against this service); these pin the guards the SQL raised, each with its message and SQLSTATE,
and the engine's reload and event around the commit.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import engine, journal_rpc
from api.bookkeeping.service import BookkeepingDatabaseError
from api.tests.bookkeeping.engine_api05 import Emitted, record_events, seeded
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_company_member, insert_draft_journal_entry, insert_lines, insert_user
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> Emitted:
  return record_events(monkeypatch)


async def asset(session: AsyncSession, s: Seeded) -> str:
  asset_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO assets (id, user_id, company_id, name, category, acquisition_date, acquisition_cost, salvage_value, useful_life_months,
                          depreciation_method, bas_asset_account, bas_accumulated_account, bas_expense_account)
      VALUES (:id, :u, :c, 'Machine', 'equipment', '2025-01-01', 100000, 0, 60, 'linear', '1220', '1229', '7832')
    """),
    {"id": asset_id, "u": s.user_id, "c": s.company_id},
  )
  return str(asset_id)


async def disposal_draft(session: AsyncSession, s: Seeded) -> str:
  draft = await insert_draft_journal_entry(session, s, source_type="system", description="Asset disposal")
  await session.execute(text("UPDATE journal_entries SET entry_date = '2026-06-30' WHERE id = :id"), {"id": draft})
  await insert_lines(
    session,
    draft,
    (
      Line("7832", debit_amount=10000),
      Line("1229", debit_amount=30000),
      Line("1930", debit_amount=80000),
      Line("1229", credit_amount=10000),
      Line("1220", credit_amount=100000),
      Line("3973", credit_amount=10000),
    ),
  )
  return str(draft)


def disposal(s: Seeded, asset_id: str, **overrides: Any) -> dict[str, Any]:
  return {
    "asset_id": asset_id,
    "fiscal_period_id": str(s.fiscal_period_id),
    "disposal_type": "sale",
    "disposed_at": "2026-06-30",
    "disposed_proceeds": 80000,
    "proceeds_vat": 0,
    "vat_treatment": "exempt",
    "current_depreciation": 10000,
    "jamkning_amount": 0,
    "jamkning_direction": "none",
    "jamkning_remaining_years": 4,
    "jamkning_total_years": 5,
    "jamkning_original_input_vat": 0,
    "jamkning_original_deduction_percent": 0,
    "jamkning_new_deduction_percent": 0,
    **overrides,
  }


async def state(session: AsyncSession, asset_id: str, entry_id: str | None) -> dict[str, Any]:
  a = (
    (
      await session.execute(
        text("SELECT disposed_at::text, disposal_type, disposal_journal_entry_id::text AS je FROM assets WHERE id = CAST(:a AS uuid)"), {"a": asset_id}
      )
    )
    .mappings()
    .one()
  )
  e = None
  if entry_id is not None:
    e = (await session.execute(text("SELECT status, voucher_number FROM journal_entries WHERE id = CAST(:e AS uuid)"), {"e": entry_id})).mappings().one()
  schedules = (
    await session.execute(
      text("SELECT planned_depreciation, journal_entry_id::text AS je FROM depreciation_schedules WHERE asset_id = CAST(:a AS uuid)"), {"a": asset_id}
    )
  ).all()
  return {"asset": dict(a), "entry": dict(e) if e else None, "schedules": [tuple(r) for r in schedules]}


async def test_posts_the_voucher_schedule_and_register_state_in_one_transaction(session: AsyncSession, emitted: Emitted) -> None:
  s = await seeded(session, "7832", "1229", "1930", "1220", "3973")
  asset_id = await asset(session, s)
  draft = await disposal_draft(session, s)
  entry = await engine.commit_asset_disposal(session, s.company_id, s.user_id, draft, disposal(s, asset_id))
  assert entry is not None
  assert (entry["status"], entry["voucher_number"], entry["commit_method"]) == ("posted", 1, "user_accept")
  after = await state(session, asset_id, draft)
  assert after["asset"] == {"disposed_at": "2026-06-30", "disposal_type": "sale", "je": draft}
  assert after["schedules"] == [(10000, draft)]
  assert [kind for kind, _ in emitted.events] == ["journal_entry.committed"]
  # The register row is immutable from here on.
  with pytest.raises(Exception, match="Cannot modify financial or disposal attributes"):
    async with session.begin_nested():
      await session.execute(text("UPDATE assets SET disposed_proceeds = 1 WHERE id = CAST(:a AS uuid)"), {"a": asset_id})


async def test_rolls_the_voucher_commit_back_when_the_register_update_fails(session: AsyncSession) -> None:
  s = await seeded(session, "7832", "1229", "1930", "1220", "3973")
  asset_id = await asset(session, s)
  draft = await disposal_draft(session, s)
  with pytest.raises(BookkeepingDatabaseError) as raised:
    await engine.commit_asset_disposal(session, s.company_id, s.user_id, draft, disposal(s, asset_id, disposal_type="invalid"))
  assert raised.value.operation == "commit_asset_disposal"
  after = await state(session, asset_id, draft)
  assert after["entry"] == {"status": "draft", "voucher_number": 0}
  assert after["asset"]["disposed_at"] is None
  assert after["schedules"] == []


async def test_without_a_draft_only_the_register_is_updated(session: AsyncSession, emitted: Emitted) -> None:
  s = await seeded(session)
  asset_id = await asset(session, s)
  assert (
    await engine.commit_asset_disposal(
      session, s.company_id, s.user_id, None, disposal(s, asset_id, disposal_type="scrap", disposed_proceeds=0, current_depreciation=0)
    )
    is None
  )
  assert (await state(session, asset_id, None))["asset"] == {"disposed_at": "2026-06-30", "disposal_type": "scrap", "je": None}
  assert emitted.events == []


@pytest.mark.parametrize(
  ("overrides", "message", "sqlstate"),
  [
    ({"disposed_proceeds": -1}, "Disposal proceeds and VAT must be non-negative", "23514"),
    ({"proceeds_vat": 100, "vat_treatment": None}, "Disposal VAT requires a VAT treatment", "23514"),
    ({"proceeds_vat": 90000}, "Disposal VAT cannot exceed gross proceeds", "23514"),
    ({"disposal_type": "scrap"}, "Scrapping (utrangering) cannot carry proceeds", "23514"),
    ({"disposed_at": "2027-01-15"}, "Fiscal period does not contain disposal date", "22007"),
  ],
)
async def test_refuses_inconsistent_disposal_metadata(session: AsyncSession, overrides: dict[str, Any], message: str, sqlstate: str) -> None:
  s = await seeded(session)
  asset_id = await asset(session, s)
  with pytest.raises(journal_rpc.RpcError) as raised:
    await journal_rpc.commit_asset_disposal(session, s.company_id, None, disposal(s, asset_id, current_depreciation=0, **overrides))
  assert (raised.value.message, raised.value.code) == (message, sqlstate)


async def test_refuses_an_unknown_or_already_disposed_asset(session: AsyncSession) -> None:
  s = await seeded(session)
  asset_id = await asset(session, s)
  await journal_rpc.commit_asset_disposal(session, s.company_id, None, disposal(s, asset_id, current_depreciation=0))
  with pytest.raises(journal_rpc.RpcError) as raised:
    await journal_rpc.commit_asset_disposal(session, s.company_id, None, disposal(s, asset_id, current_depreciation=0))
  assert (raised.value.message, raised.value.code) == (f"Asset not found or already disposed: {asset_id}", "P0002")


async def test_refuses_a_closed_period_and_the_company_lock_date(session: AsyncSession) -> None:
  s = await seeded(session)
  asset_id = await asset(session, s)
  await session.execute(
    text("INSERT INTO company_settings (company_id, user_id, bookkeeping_locked_through) VALUES (:c, :u, '2026-06-30')"), {"c": s.company_id, "u": s.user_id}
  )
  with pytest.raises(journal_rpc.RpcError) as raised:
    await journal_rpc.commit_asset_disposal(session, s.company_id, None, disposal(s, asset_id, current_depreciation=0))
  assert (raised.value.message, raised.value.code) == ("Bookkeeping is locked through 2026-06-30", "23514")
  await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :fp"), {"fp": s.fiscal_period_id})
  with pytest.raises(journal_rpc.RpcError) as locked:
    await journal_rpc.commit_asset_disposal(session, s.company_id, None, disposal(s, asset_id, current_depreciation=0))
  assert (locked.value.message, locked.value.code) == ("Cannot dispose asset in a locked or closed fiscal period", "23514")


async def test_refuses_current_depreciation_without_a_voucher_and_a_draft_that_does_not_match(session: AsyncSession) -> None:
  s = await seeded(session, "7832", "1229", "1930", "1220", "3973")
  asset_id = await asset(session, s)
  with pytest.raises(journal_rpc.RpcError) as no_voucher:
    await journal_rpc.commit_asset_disposal(session, s.company_id, None, disposal(s, asset_id))
  assert (no_voucher.value.message, no_voucher.value.code) == ("Current depreciation requires a disposal voucher", "23514")
  manual = await insert_draft_journal_entry(session, s)
  with pytest.raises(journal_rpc.RpcError) as wrong_draft:
    await journal_rpc.commit_asset_disposal(session, s.company_id, str(manual), disposal(s, asset_id))
  assert (wrong_draft.value.message, wrong_draft.value.code) == (f"Valid disposal draft not found: {manual}", "P0002")


async def test_refuses_when_depreciation_is_already_posted_for_the_period_or_a_later_one(session: AsyncSession) -> None:
  s = await seeded(session, "7832", "1229", "1930", "1220", "3973")
  asset_id = await asset(session, s)
  draft = await disposal_draft(session, s)
  posted = await engine.create_journal_entry(
    session,
    s.company_id,
    s.user_id,
    {
      "fiscal_period_id": str(s.fiscal_period_id),
      "entry_date": "2026-05-31",
      "description": "Avskrivning",
      "source_type": "year_end",
      "lines": [{"account_number": "7832", "debit_amount": 5000, "credit_amount": 0}, {"account_number": "1229", "debit_amount": 0, "credit_amount": 5000}],
    },
  )
  await session.execute(
    text("""
      INSERT INTO depreciation_schedules (user_id, company_id, asset_id, fiscal_period_id, planned_depreciation, journal_entry_id, posted_at)
      VALUES (:u, :c, CAST(:a AS uuid), :fp, 5000, CAST(:e AS uuid), now())
    """),
    {"u": s.user_id, "c": s.company_id, "a": asset_id, "fp": s.fiscal_period_id, "e": posted["id"]},
  )
  with pytest.raises(journal_rpc.RpcError) as raised:
    await journal_rpc.commit_asset_disposal(session, s.company_id, draft, disposal(s, asset_id))
  assert (raised.value.message, raised.value.code) == (f"Depreciation was posted concurrently for asset {asset_id}", "23514")


async def test_refuses_a_viewer_and_a_non_member(session: AsyncSession) -> None:
  s = await seeded(session)
  asset_id = await asset(session, s)
  viewer: UUID = await insert_user(session)
  await insert_company_member(session, s.company_id, viewer, "viewer")
  outsider = await insert_user(session)
  for user in (viewer, outsider):
    async with as_user(session, user, s.company_id):
      with pytest.raises(journal_rpc.RpcError) as raised:
        await journal_rpc.commit_asset_disposal(session, s.company_id, None, disposal(s, asset_id, current_depreciation=0))
    assert (raised.value.message, raised.value.code) == (f"unauthorized asset disposal for company {s.company_id}", "42501")


async def test_a_failed_reload_after_the_commit_is_reported_never_undone(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, emitted: Emitted) -> None:
  s = await seeded(session, "7832", "1229", "1930", "1220", "3973")
  asset_id = await asset(session, s)
  draft = await disposal_draft(session, s)

  async def timeout(*args: Any) -> tuple[None, str]:
    return None, "timeout"

  monkeypatch.setattr(engine, "_reload_posted_entry", timeout)
  with pytest.raises(BookkeepingDatabaseError) as raised:
    await engine.commit_asset_disposal(session, s.company_id, s.user_id, draft, disposal(s, asset_id))
  assert raised.value.operation == "fetch_asset_disposal_entry"
  assert str(raised.value).endswith("disposal voucher is committed but could not be reloaded: timeout")
  assert (await state(session, asset_id, draft))["entry"]["status"] == "posted"
  assert emitted.events == []


async def component(session: AsyncSession, s: Seeded, asset_id: str, name: str, cost: int) -> str:
  row = await session.execute(
    text("""
      INSERT INTO asset_components (user_id, company_id, asset_id, name, cost, useful_life_months, acquisition_date)
      VALUES (:u, :c, CAST(:a AS uuid), :n, :cost, 60, '2025-01-01') RETURNING id::text
    """),
    {"u": s.user_id, "c": s.company_id, "a": asset_id, "n": name, "cost": cost},
  )
  return row.scalar_one()


async def test_splits_the_disposal_date_depreciation_over_the_active_components(session: AsyncSession, emitted: Emitted) -> None:
  s = await seeded(session, "7832", "1229", "1930", "1220", "3973")
  asset_id = await asset(session, s)
  frame, motor = await component(session, s, asset_id, "Stomme", 60000), await component(session, s, asset_id, "Motor", 40000)
  draft = await disposal_draft(session, s)

  def split(**amounts: int) -> list[dict[str, Any]]:
    ids = {"frame": frame, "motor": motor}
    return [{"component_id": ids[k], "amount": v, "expected_opening_amount": 0, "expected_opening_date": None} for k, v in amounts.items()]

  for components, message in (
    (None, "ASSET_COMPONENTS_CHANGED"),
    (split(frame=10000), "ASSET_COMPONENTS_CHANGED"),
    (split(frame=6000, motor=3000), "does not match the depreciation total"),
    ([{**row, "expected_opening_amount": 5} for row in split(frame=6000, motor=4000)], "ASSET_OPENING_CHANGED"),
  ):
    with pytest.raises(journal_rpc.RpcError, match=message):
      async with session.begin_nested():
        await journal_rpc.commit_asset_disposal(session, s.company_id, draft, disposal(s, asset_id, components=components))
  assert (await state(session, asset_id, draft))["entry"] == {"status": "draft", "voucher_number": 0}

  await engine.commit_asset_disposal(session, s.company_id, s.user_id, draft, disposal(s, asset_id, components=split(frame=6000, motor=4000)))
  rows = await session.execute(
    text("SELECT component_id::text, amount::int FROM depreciation_schedule_components WHERE company_id = :c ORDER BY amount DESC"), {"c": s.company_id}
  )
  assert [tuple(r) for r in rows] == [(frame, 6000), (motor, 4000)]
