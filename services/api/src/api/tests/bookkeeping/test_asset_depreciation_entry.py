"""Port of src/lib/bookkeeping/__tests__/asset-depreciation-entry.test.ts (9 cases): createAssetDepreciationEntry, the
engine entry point that posts a planenlig avskrivning voucher and its depreciation_schedules link as one transaction
(commit_asset_depreciation, issue #2779).

The draft is created for real (createDraftEntry against the migrated database). commit_asset_depreciation is the
assets module's RPC, a PortStub until assets lands; it is replaced here as the TS mocked supabase.rpc: on success it
commits the draft through the real commit_journal_entry and answers the schedule row, on refusal it raises the
SQLSTATE the RPC sets. These cases pin the engine's side of the contract: what it sends, how it maps the SQLSTATEs,
that a draft is never stranded and that a committed voucher is never mistaken for a failure.
"""

from typing import Any

import pytest
from api.assets import service as assets
from api.bookkeeping import engine, journal_rpc
from api.bookkeeping.service import AssetComponentsChangedError, AssetDepreciationRefusedError, AssetOpeningChangedError, BookkeepingDatabaseError
from api.common.errors import error_response, get_structured_error
from api.tests.bookkeeping.engine_api05 import Emitted, entry_row, record_events, seeded
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.fixtures.pg import Seeded
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

LINK = {
  "asset_id": "aaaaaaaa-0000-4000-8000-000000000001",
  "planned_depreciation": 20000,
  "opening_accumulated_depreciation": 60000,
  "opening_depreciation_date": "2024-12-31",
}


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> Emitted:
  return record_events(monkeypatch)


def entry_input(s: Seeded) -> dict[str, Any]:
  return {
    "fiscal_period_id": str(s.fiscal_period_id),
    "entry_date": "2026-12-31",
    "description": "Planenlig avskrivning 2026: Maskin",
    "source_type": "year_end",
    "lines": [
      {"account_number": "7832", "debit_amount": 20000, "credit_amount": 0},
      {"account_number": "1229", "debit_amount": 0, "credit_amount": 20000},
    ],
  }


class Rpc:
  """commit_asset_depreciation as the TS mocked it: the calls it got, and what it answers."""

  def __init__(self, *, rows: list[dict[str, Any]] | None = None, error: tuple[str, str] | None = None) -> None:
    self.rows = rows
    self.error = error
    self.calls: list[tuple[Any, ...]] = []
    self.kwargs: list[dict[str, Any]] = []

  async def __call__(self, session: AsyncSession, company_id: Any, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
    self.calls.append((str(company_id), *args))
    self.kwargs.append(kwargs)
    if self.error is not None:
      raise journal_rpc.RpcError(self.error[1], self.error[0])
    entry_id = args[1]
    await journal_rpc.commit_journal_entry(session, company_id, entry_id, None, None)
    return self.rows if self.rows is not None else [{"voucher_number": 1, "schedule_id": "5c4ed01e-0000-4000-8000-000000000001"}]


def install(monkeypatch: pytest.MonkeyPatch, rpc: Rpc) -> Rpc:
  monkeypatch.setattr(assets, "commit_asset_depreciation", rpc)
  return rpc


async def draft_id(session: AsyncSession, s: Seeded) -> str:
  return (
    await session.execute(text("SELECT id::text FROM journal_entries WHERE company_id = :c AND source_type = 'year_end'"), {"c": s.company_id})
  ).scalar_one()


async def test_sends_the_draft_asset_and_amount_to_one_rpc_and_returns_the_posted_entry_with_its_schedule_id(
  session: AsyncSession, monkeypatch: pytest.MonkeyPatch, emitted: Emitted
) -> None:
  s = await seeded(session, "7832", "1229")
  rpc = install(monkeypatch, Rpc(rows=[{"voucher_number": 1, "schedule_id": "5c4ed01e-0000-4000-8000-000000000001"}]))
  result = await engine.create_asset_depreciation_entry(session, s.company_id, s.user_id, entry_input(s), LINK)
  entry = result["entry"]
  assert result["scheduleId"] == "5c4ed01e-0000-4000-8000-000000000001"
  assert (entry["status"], entry["voucher_number"], entry["source_type"]) == ("posted", 1, "year_end")
  assert rpc.calls == [(str(s.company_id), LINK["asset_id"], entry["id"], str(s.fiscal_period_id), 20000, 60000, "2024-12-31")]
  # The regression itself: the engine writes nothing to the register. The link is written inside the RPC or not at all.
  assert await session.scalar(text("SELECT count(*) FROM depreciation_schedules WHERE company_id = :c"), {"c": s.company_id}) == 0
  committed = emitted.of("journal_entry.committed")
  assert len(committed) == 1
  assert (committed[0].entry, committed[0].user_id, committed[0].company_id) == (entry, str(s.user_id), str(s.company_id))


async def test_sends_the_component_split_of_a_component_asset_and_nothing_for_any_other(
  session: AsyncSession, monkeypatch: pytest.MonkeyPatch, emitted: Emitted
) -> None:
  s = await seeded(session, "7832", "1229")
  rpc = install(monkeypatch, Rpc())
  components = [{"component_id": "cccccccc-0000-4000-8000-000000000001", "amount": 20000}]
  await engine.create_asset_depreciation_entry(session, s.company_id, s.user_id, entry_input(s), LINK)
  await engine.create_asset_depreciation_entry(session, s.company_id, s.user_id, entry_input(s), {**LINK, "components": components})
  assert rpc.kwargs == [{}, {"components": components}]


async def test_maps_23505_to_already_posted_and_cancels_the_draft(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, emitted: Emitted) -> None:
  s = await seeded(session, "7832", "1229")
  install(monkeypatch, Rpc(error=("23505", "Depreciation is already posted")))
  with pytest.raises(AssetDepreciationRefusedError) as raised:
    await engine.create_asset_depreciation_entry(session, s.company_id, s.user_id, entry_input(s), LINK)
  assert (raised.value.reason, raised.value.code) == ("already_posted", "ASSET_DEPRECIATION_REFUSED")
  assert (await entry_row(session, await draft_id(session, s)))["status"] == "cancelled"
  assert emitted.of("journal_entry.committed") == []


async def test_requires_recalculation_after_an_opening_edit_and_cancels_the_unposted_draft(
  session: AsyncSession, monkeypatch: pytest.MonkeyPatch, emitted: Emitted
) -> None:
  s = await seeded(session, "7832", "1229")
  install(monkeypatch, Rpc(error=("PT409", "ASSET_OPENING_CHANGED")))
  with pytest.raises(AssetOpeningChangedError) as raised:
    await engine.create_asset_depreciation_entry(session, s.company_id, s.user_id, entry_input(s), LINK)
  assert not isinstance(raised.value, AssetDepreciationRefusedError)
  structured = get_structured_error(raised.value)
  assert (structured.code, structured.retryable) == ("ASSET_OPENING_CHANGED", False)
  assert error_response(raised.value).status_code == 409
  assert (await entry_row(session, await draft_id(session, s)))["status"] == "cancelled"
  assert emitted.of("journal_entry.committed") == []


async def test_requires_recalculation_after_the_components_changed_and_cancels_the_unposted_draft(
  session: AsyncSession, monkeypatch: pytest.MonkeyPatch, emitted: Emitted
) -> None:
  s = await seeded(session, "7832", "1229")
  install(monkeypatch, Rpc(error=("PT409", "ASSET_COMPONENTS_CHANGED")))
  with pytest.raises(AssetComponentsChangedError):
    await engine.create_asset_depreciation_entry(session, s.company_id, s.user_id, entry_input(s), LINK)
  assert (await entry_row(session, await draft_id(session, s)))["status"] == "cancelled"
  assert emitted.of("journal_entry.committed") == []


async def test_maps_p0002_to_asset_not_found_and_cancels_the_draft(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  s = await seeded(session, "7832", "1229")
  install(monkeypatch, Rpc(error=("P0002", "Asset not found: asset-1")))
  with pytest.raises(AssetDepreciationRefusedError) as raised:
    await engine.create_asset_depreciation_entry(session, s.company_id, s.user_id, entry_input(s), LINK)
  assert raised.value.reason == "asset_not_found"
  assert (await entry_row(session, await draft_id(session, s)))["status"] == "cancelled"


async def test_does_not_swallow_a_bad_draft_22023_as_a_skip_and_the_draft_is_still_cancelled(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  s = await seeded(session, "7832", "1229")
  install(monkeypatch, Rpc(error=("22023", "Valid depreciation draft not found")))
  with pytest.raises(BookkeepingDatabaseError) as raised:
    await engine.create_asset_depreciation_entry(session, s.company_id, s.user_id, entry_input(s), LINK)
  assert not isinstance(raised.value, AssetDepreciationRefusedError)
  assert raised.value.operation == "commit_asset_depreciation"
  assert (await entry_row(session, await draft_id(session, s)))["status"] == "cancelled"


async def test_surfaces_any_other_database_failure_and_cancels_the_draft(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  s = await seeded(session, "7832", "1229")
  install(monkeypatch, Rpc(error=("P0001", "Journal entry draft-1 is not balanced")))
  with pytest.raises(BookkeepingDatabaseError, match="is not balanced"):
    await engine.create_asset_depreciation_entry(session, s.company_id, s.user_id, entry_input(s), LINK)
  assert (await entry_row(session, await draft_id(session, s)))["status"] == "cancelled"


async def test_never_cancels_after_a_successful_rpc_a_failed_reload_is_reported_as_a_reload_failure(
  session: AsyncSession, monkeypatch: pytest.MonkeyPatch, emitted: Emitted
) -> None:
  s = await seeded(session, "7832", "1229")
  install(monkeypatch, Rpc())

  async def timeout(session: AsyncSession, company_id: Any, entry_id: str) -> tuple[None, str]:
    return None, "timeout"

  monkeypatch.setattr(engine, "_reload_posted_entry", timeout)
  with pytest.raises(BookkeepingDatabaseError) as raised:
    await engine.create_asset_depreciation_entry(session, s.company_id, s.user_id, entry_input(s), LINK)
  assert raised.value.operation == "fetch_asset_depreciation_entry"
  assert "is committed but could not be reloaded" in str(raised.value)
  # Voucher and link are committed: nothing cancelled it.
  assert (await entry_row(session, await draft_id(session, s)))["status"] == "posted"
  assert emitted.of("journal_entry.committed") == []


async def test_retries_the_reload_once_before_giving_up(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  s = await seeded(session, "7832", "1229")
  install(monkeypatch, Rpc())
  real = engine._reload_posted_entry
  attempts: list[str] = []

  async def blip_once(session: AsyncSession, company_id: Any, entry_id: str) -> Any:
    attempts.append(entry_id)
    if len(attempts) == 1:
      return None, "blip"
    return await real(session, company_id, entry_id)

  monkeypatch.setattr(engine, "_reload_posted_entry", blip_once)
  result = await engine.create_asset_depreciation_entry(session, s.company_id, s.user_id, entry_input(s), LINK)
  assert result["entry"]["status"] == "posted"
  assert len(attempts) == 2


async def test_treats_an_rpc_that_reports_no_schedule_row_as_a_failure_not_as_a_posting(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  s = await seeded(session, "7832", "1229")
  install(monkeypatch, Rpc(rows=[]))
  with pytest.raises(BookkeepingDatabaseError):
    await engine.create_asset_depreciation_entry(session, s.company_id, s.user_id, entry_input(s), LINK)
