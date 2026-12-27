"""propose_annual_postings and commit_annual_postings: ports, under src/lib/bokslut/assets/__tests__/, of
depreciation-engine.engine-input.test.ts (4 cases), depreciation-posting.test.ts (7), the proposal cases of
depreciation-prospective.test.ts (2) and depreciation-more-than-1000.test.ts (1), plus the unit engine's lines against
real rows.

The engine-input cases record what a posting hands the engine, call by call, against Accounted's committed fixture
(fixtures/depreciation_engine.engine-input.json, copied verbatim); only the engine's two calls are replaced there."""

import json
import re
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.assets import service as asset_rpc
from api.bookkeeping import engine
from api.bookkeeping.journal_rpc import RpcError
from api.bookkeeping.service import BookkeepingDatabaseError
from api.closing import service as closing
from api.settings import settings
from api.tests.assets.pg_assets import (
  commit_depreciation,
  insert_asset,
  insert_building,
  insert_component,
  insert_depreciation_draft,
  insert_unposted_schedule,
  run,
  schedule_rows,
)
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.bookkeeping.engine_api05 import insert_accounts
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.bookkeeping.test_accruals_route_engine_input import events_of
from api.tests.fixtures.engine_input import event_inserts, event_links_of, left_out, record_engine_call, seed_recorded_company, without_event_links
from api.tests.fixtures.pg import Seeded, insert_fiscal_period, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent / "fixtures" / "depreciation_engine.engine-input.json"
RECORDED = Seeded(
  user_id=UUID("00000000-0000-4000-8000-00000000a001"),
  company_id=UUID("00000000-0000-4000-8000-00000000c001"),
  fiscal_period_id=UUID("00000000-0000-4000-8000-00000000f001"),
)


def asset_id(number: int) -> str:
  return f"00000000-0000-4000-8000-{number:012d}"


def recorded_asset(number: int, name: str = "Fräsmaskin", **columns: Any) -> dict[str, Any]:
  return {"id": asset_id(number), "name": name, **columns}


TWO_ASSETS = "two assets, one acquired mid-year"
SCENARIOS: list[tuple[str, list[dict[str, Any]], list[int]]] = [
  (
    TWO_ASSETS,
    [recorded_asset(1), recorded_asset(2, "Server", acquisition_date=date(2026, 4, 1), acquisition_cost=36_000, useful_life_months=36)],
    [1, 2],
  ),
  (
    "an asset that arrived partly depreciated from the previous system",
    [
      recorded_asset(
        3,
        "Truck",
        acquisition_date=date(2024, 1, 1),
        acquisition_cost=240_000,
        useful_life_months=96,
        opening_accumulated_depreciation=60_000,
        opening_depreciation_date=date(2025, 12, 31),
      )
    ],
    [3],
  ),
  (
    "an asset already posted in the period is skipped, the other posted",
    [recorded_asset(4, "Svetsaggregat"), recorded_asset(5, "Kompressor", acquisition_cost=48_000, useful_life_months=48)],
    [4, 5],
  ),
  (
    "only the assets the caller names",
    [
      recorded_asset(6, "Bärbar dator", acquisition_date=date(2026, 7, 1), acquisition_cost=24_000, useful_life_months=48),
      recorded_asset(7, "Skrivare"),
    ],
    [6],
  ),
]
ALREADY_POSTED = 4


async def change(session: AsyncSession, asset: UUID | str, **columns: Any) -> None:
  await run(session, f"UPDATE assets SET {', '.join(f'{column} = :{column}' for column in columns)} WHERE id = :asset", asset=asset, **columns)


async def seed_scenarios(session: AsyncSession) -> None:
  await seed_recorded_company(session, str(RECORDED.company_id), str(RECORDED.user_id))
  await run(
    session,
    "INSERT INTO fiscal_periods (id, user_id, company_id, name, period_start, period_end) VALUES (:id, :u, :c, '2026', '2026-01-01', '2026-12-31')",
    id=RECORDED.fiscal_period_id,
    u=RECORDED.user_id,
    c=RECORDED.company_id,
  )
  for _, assets, _ in SCENARIOS:
    for asset in assets:
      await change(session, await insert_asset(session, RECORDED), **asset)
  await commit_depreciation(session, RECORDED, UUID(asset_id(ALREADY_POSTED)), await insert_depreciation_draft(session, RECORDED))


def in_numbers(value: Any) -> Any:
  """A recorded call as JSON carried it: the money as numbers, the ids as text."""
  return json.loads(json.dumps(value, default=lambda v: float(v) if isinstance(v, Decimal) else str(v)))


async def run_scenarios(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  out: list[dict[str, Any]] = []
  for index, (name, _, named) in enumerate(SCENARIOS):
    drafts: list[list[Any]] = []
    commits: list[list[Any]] = []

    async def draft(*args: Any, _calls: list[list[Any]] = drafts, _index: int = index, **kwargs: Any) -> dict[str, Any]:
      _calls.append([*left_out(args), *([kwargs] if kwargs else [])])
      return {"id": f"je-{_index}-{len(_calls)}", "status": "draft", "fiscal_period_id": args[3]["fiscal_period_id"]}

    async def commit(*args: Any, _calls: list[list[Any]] = commits) -> dict[str, Any]:
      _calls.append(list(args))
      return {"entry": {"id": args[3]["id"], "status": "posted"}, "scheduleId": f"sched-{args[3]['id']}"}

    monkeypatch.setattr(engine, "create_draft_entry", draft)
    monkeypatch.setattr(engine, "commit_asset_depreciation", commit)
    with event_inserts((await session.connection()).sync_connection) as inserts:
      result = await closing.commit_annual_postings(
        session, RECORDED.company_id, RECORDED.user_id, str(RECORDED.fiscal_period_id), asset_ids=[asset_id(number) for number in named]
      )
    assert [line["entry"]["id"] for line in result["posted"]] == [call[3]["id"] for call in commits], name
    out.append(
      {
        "name": name,
        "drafts": [in_numbers(record_engine_call(call)) for call in drafts],
        "commits": [in_numbers(record_engine_call(call)) for call in commits],
        "event_writes": len(inserts),
      }
    )
  return out


def as_recorded(ran: dict[str, Any]) -> dict[str, Any]:
  """The fixture's one createAssetDepreciationEntry call per posting, from its draft and its commit."""
  calls = []
  for draft, commit in zip(ran["drafts"], ran["commits"], strict=True):
    assert (draft[0], commit[0], commit[1:4]) == (4, 5, draft[1:4])
    calls.append([5, *draft[1:5], commit[5]])
  return {"name": ran["name"], "createAssetDepreciationEntry": calls}


class TestEngineInput:
  @pytest_asyncio.fixture(autouse=True)
  async def _register(self, session: AsyncSession) -> None:
    await seed_scenarios(session)

  @pytest.fixture
  def posting_events(self, monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
    return lambda mode: monkeypatch.setattr(settings, "POSTING_EVENTS", mode)

  async def test_hands_the_engine_exactly_what_it_handed_it_before_the_port(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, posting_events: Callable[[str], None]
  ) -> None:
    posting_events("")
    runs = await run_scenarios(session, monkeypatch)
    assert [ran["event_writes"] for ran in runs] == [0] * len(SCENARIOS)
    assert [as_recorded(ran) for ran in runs] == json.loads(FIXTURE.read_text(encoding="utf-8"))

  async def test_with_posting_events_shadow_drafts_with_only_the_link_added_and_commits_exactly_as_before(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, posting_events: Callable[[str], None]
  ) -> None:
    posting_events("off")
    off = await run_scenarios(session, monkeypatch)
    posting_events("shadow")
    for before, after in zip(off, await run_scenarios(session, monkeypatch), strict=True):
      assert [without_event_links(call) for call in after["drafts"]] == before["drafts"], after["name"]
      links = [link for call in after["drafts"] for link in event_links_of(call)]
      assert [(link["role"], link["onFailure"]) for link in links] == [("produced", "log")] * len(before["drafts"]), after["name"]
      assert len(await events_of(session, [link["id"] for link in links])) == after["event_writes"] == len(before["drafts"]), after["name"]
      assert after["commits"] == before["commits"], after["name"]

  async def test_with_posting_events_shadow_a_refused_event_write_still_posts_with_exactly_the_off_calls(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, posting_events: Callable[[str], None]
  ) -> None:
    posting_events("off")
    off = await run_scenarios(session, monkeypatch)
    await refuse_writes(session, "business_events")
    posting_events("shadow")
    refused = await run_scenarios(session, monkeypatch)
    assert [ran["event_writes"] for ran in refused] == [len(ran["drafts"]) for ran in off]
    assert [(ran["drafts"], ran["commits"]) for ran in refused] == [(ran["drafts"], ran["commits"]) for ran in off]

  async def test_records_what_happened_in_business_terms(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, posting_events: Callable[[str], None]
  ) -> None:
    posting_events("shadow")
    runs = await run_scenarios(session, monkeypatch)
    recorded = [await events_of(session, [link["id"] for call in ran["drafts"] for link in event_links_of(call)]) for ran in runs]
    assert [(event["subject_id"], event["amount"]) for event in recorded[0]] == [(asset_id(1), 20_000), (asset_id(2), 9_041)]
    expected = {
      "kind": "asset.depreciated",
      "category": None,
      "occurred_on": "2026-12-31",
      "subject_type": "asset",
      "party_type": None,
      "currency": "SEK",
      "tax_amounts": [],
      "pending_operation_id": None,
      "jurisdiction": "SE",
    }
    for event in (event for events in recorded for event in events):
      assert {key: event[key] for key in expected} == expected
      assert event["evidence"]["link_basis"] == "user_created"
      assert event["amount_sek"] == event["amount"]
      assert re.match(r"^se\.asset-depreciation@", event["mapping_version"])


@pytest_asyncio.fixture
async def seed(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Seeded:
  """A company with an open 2026 and the accounts a depreciation books on."""
  fake_engine_owner_stubs(monkeypatch)
  seeded = await seed_company(session)
  await insert_accounts(session, seeded.company_id, seeded.user_id, "7832", "1229", "7821", "1119")
  return seeded


async def propose(session: AsyncSession, seed: Seeded, period: UUID | None = None) -> dict[str, Any]:
  return await closing.propose_annual_postings(session, seed.company_id, str(period or seed.fiscal_period_id))


async def commit(session: AsyncSession, seed: Seeded, *, period: UUID | None = None, asset_ids: list[str] | None = None) -> dict[str, Any]:
  return await closing.commit_annual_postings(session, seed.company_id, seed.user_id, str(period or seed.fiscal_period_id), asset_ids=asset_ids)


async def year(session: AsyncSession, seed: Seeded, y: int) -> UUID:
  return await insert_fiscal_period(session, seed.user_id, seed.company_id, period_start=date(y, 1, 1), period_end=date(y, 12, 31), name=str(y))


async def entry_statuses(session: AsyncSession, seed: Seeded) -> list[str]:
  rows = await session.execute(text("SELECT status FROM journal_entries WHERE company_id = :c ORDER BY status"), {"c": seed.company_id})
  return list(rows.scalars())


def refuse_once(monkeypatch: pytest.MonkeyPatch, refused: UUID, message: str, code: str) -> None:
  """commit_asset_depreciation refuses one asset, as when another session got to its row first."""
  real = asset_rpc.commit_asset_depreciation

  async def rpc(session: AsyncSession, company_id: Any, asset: str, *args: Any, **kwargs: Any) -> Any:
    if asset == str(refused):
      raise RpcError(message, code)
    return await real(session, company_id, asset, *args, **kwargs)

  monkeypatch.setattr(asset_rpc, "commit_asset_depreciation", rpc)


class TestCommitAnnualPostings:
  async def test_posts_one_voucher_per_asset_with_its_register_row(self, session: AsyncSession, seed: Seeded) -> None:
    machine, truck = await insert_asset(session, seed, name="Maskin"), await insert_asset(session, seed, name="Truck")
    result = await commit(session, seed)
    assert result["skipped"] == []
    assert {line["assetId"] for line in result["posted"]} == {str(machine), str(truck)}
    assert sorted(line["entry"]["voucher_number"] for line in result["posted"]) == [1, 2]
    (posted,) = [line for line in result["posted"] if line["assetId"] == str(machine)]
    entry = posted["entry"]
    assert (entry["status"], str(entry["entry_date"]), entry["source_type"]) == ("posted", "2026-12-31", "year_end")
    assert entry["description"] == "Planenlig avskrivning 2026: Maskin"
    lines = await session.execute(
      text("SELECT account_number, debit_amount, credit_amount, line_description FROM journal_entry_lines WHERE journal_entry_id = :e ORDER BY 1 DESC"),
      {"e": UUID(entry["id"])},
    )
    assert [tuple(line) for line in lines] == [("7832", 20_000, 0, "Avskrivning Maskin"), ("1229", 0, 20_000, "Ack. avskrivning Maskin")]
    # The register records exactly what the voucher books.
    (row,) = await schedule_rows(session, machine)
    assert (str(row["id"]), str(row["journal_entry_id"]), row["planned_depreciation"]) == (posted["scheduleId"], entry["id"], 20_000)

  async def test_carries_the_opening_snapshot_the_proposal_used(self, session: AsyncSession, seed: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    asset = await insert_asset(session, seed)
    await change(session, asset, opening_accumulated_depreciation=10_000, opening_depreciation_date=date(2026, 6, 30))
    links: list[Any] = []
    real = engine.commit_asset_depreciation

    async def door(*args: Any) -> Any:
      links.append(args[4])
      return await real(*args)

    monkeypatch.setattr(engine, "commit_asset_depreciation", door)
    # 90 000 over the 54 months left: 184 of 365 days of 20 000. The RPC refuses a snapshot that is not the asset's.
    assert len((await commit(session, seed))["posted"]) == 1
    assert links == [
      {"asset_id": str(asset), "planned_depreciation": 10_082, "opening_accumulated_depreciation": 10_000, "opening_depreciation_date": "2026-06-30"}
    ]

  async def test_skips_an_asset_already_posted_without_asking_the_engine(self, session: AsyncSession, seed: Seeded) -> None:
    asset = await insert_asset(session, seed)
    await commit(session, seed)
    assert await commit(session, seed) == {"posted": [], "skipped": [{"assetId": str(asset), "reason": "already_posted"}]}
    assert await entry_statuses(session, seed) == ["posted"]

  @pytest.mark.parametrize(
    ("message", "code", "reason"),
    [
      pytest.param("already posted", "23505", "already_posted", id="someone else posted it first"),
      pytest.param("Asset not found", "P0002", "asset_not_found", id="deleted while its posting waited on the row lock"),
    ],
  )
  async def test_skips_a_refused_asset_and_carries_on(
    self, session: AsyncSession, seed: Seeded, monkeypatch: pytest.MonkeyPatch, message: str, code: str, reason: str
  ) -> None:
    refused, other = await insert_asset(session, seed, name="Maskin"), await insert_asset(session, seed, name="Truck")
    refuse_once(monkeypatch, refused, message, code)
    result = await commit(session, seed)
    assert result["skipped"] == [{"assetId": str(refused), "reason": reason}]
    assert [line["assetId"] for line in result["posted"]] == [str(other)]
    assert await entry_statuses(session, seed) == ["cancelled", "posted"]

  async def test_a_real_failure_stops_the_batch(self, session: AsyncSession, seed: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = await insert_asset(session, seed, name="Maskin"), await insert_asset(session, seed, name="Truck")
    # The same day acquired: the register lists them by id.
    refuse_once(monkeypatch, min(first, second), "Cannot post in a locked period", "P0001")
    with pytest.raises(BookkeepingDatabaseError, match="locked period"):
      await commit(session, seed)
    assert await entry_statuses(session, seed) == ["cancelled"]

  async def test_posts_only_the_assets_the_caller_names(self, session: AsyncSession, seed: Seeded) -> None:
    await insert_asset(session, seed, name="Maskin")
    truck = await insert_asset(session, seed, name="Truck")
    result = await commit(session, seed, asset_ids=[str(truck)])
    assert ([line["assetId"] for line in result["posted"]], result["skipped"]) == ([str(truck)], [])
    assert await entry_statuses(session, seed) == ["posted"]


class TestProposeAnnualPostings:
  async def test_replans_an_asset_whose_life_was_changed_after_posting(self, session: AsyncSession, seed: Seeded) -> None:
    asset = await insert_asset(session, seed)
    await change(session, asset, acquisition_date=date(2023, 1, 1), useful_life_months=120)
    for y in (2023, 2024, 2025):
      assert len((await commit(session, seed, period=await year(session, seed, y)))["posted"]) == 1
    await change(session, asset, useful_life_months=240)
    (item,) = (await propose(session, seed))["items"]
    # 70 000 left over the 17 remaining years; three years posted at 10 000 before.
    assert (item["amount"], item["netBookValueAfter"], item["proRated"]) == (4_118, 100_000 - 30_000 - 4_118, False)

  async def test_the_unit_engine_counts_only_earlier_years_as_history(self, session: AsyncSession, seed: Seeded) -> None:
    asset = await insert_asset(session, seed)
    # Starts 1 July (K3 17.18), so the unit engine plans it.
    await change(session, asset, acquisition_date=date(2025, 1, 1), acquisition_cost=120_000, useful_life_months=120)
    await change(session, asset, depreciation_start_date=date(2025, 7, 1))
    before, ahead = await year(session, seed, 2025), await year(session, seed, 2027)
    for period in (before, ahead):
      assert len((await commit(session, seed, period=period))["posted"]) == 1
    booked = [(row["planned_depreciation"]) for row in await schedule_rows(session, asset)]
    assert sorted(booked)[0] == 6_049
    (item,) = (await propose(session, seed))["items"]
    # What is left after 2025 over the 9.5 years left; 2027's posting is not before 2026.
    assert item["amount"] == 11_995
    assert item["netBookValueAfter"] == 120_000 - 6_049 - 11_995

  async def test_sums_every_prior_posted_schedule_into_the_restvarde(self, session: AsyncSession, seed: Seeded) -> None:
    asset = await insert_asset(session, seed)
    await change(session, asset, acquisition_date=date(2022, 1, 1))
    for y in range(2022, 2026):
      await commit(session, seed, period=await year(session, seed, y))
    proposal = await propose(session, seed)
    assert proposal["items"][0]["netBookValueAfter"] == 0
    assert (proposal["totalAmount"], proposal["fiscalPeriod"]["name"], proposal["items"][0]["asset"]["id"]) == (20_000, "2026", str(asset))

  async def test_leaves_out_an_asset_disposed_before_the_period_and_one_fully_depreciated(self, session: AsyncSession, seed: Seeded) -> None:
    await insert_asset(session, seed, disposed=True)
    spent = await insert_asset(session, seed)
    await change(session, spent, acquisition_date=date(2020, 1, 1))
    following = await year(session, seed, 2027)
    assert await propose(session, seed, following) == {
      "fiscalPeriod": {"id": str(following), "name": "2027", "period_start": "2027-01-01", "period_end": "2027-12-31"},
      "items": [],
      "totalAmount": 0,
    }

  async def test_names_the_periods_schedule_row(self, session: AsyncSession, seed: Seeded) -> None:
    fresh, drafted, posted = [await insert_asset(session, seed, name=name) for name in ("Ny", "Utkast", "Bokförd")]
    draft_row = await insert_unposted_schedule(session, seed, drafted)
    (line,) = (await commit(session, seed, asset_ids=[str(posted)]))["posted"]
    items = {item["asset"]["id"]: item for item in (await propose(session, seed))["items"]}
    assert "existingScheduleId" not in items[str(fresh)]
    assert items[str(fresh)]["existingJournalEntryId"] is None
    assert (items[str(drafted)]["existingScheduleId"], items[str(drafted)]["existingJournalEntryId"]) == (str(draft_row), None)
    assert (items[str(posted)]["existingScheduleId"], items[str(posted)]["existingJournalEntryId"]) == (line["scheduleId"], line["entry"]["id"])

  async def test_a_component_asset_is_planned_and_posted_per_component(self, session: AsyncSession, seed: Seeded) -> None:
    building = await insert_building(session, seed, cost=350_000, life=60)
    roof = await insert_component(session, seed, building, "Tak", 100_000, 120, sort=0)
    frame = await insert_component(session, seed, building, "Stomme", 200_000, 600, sort=1)
    land = await insert_component(session, seed, building, "Mark", 50_000, None, sort=2)
    (item,) = (await propose(session, seed))["items"]
    assert [(line["componentId"], line["name"], line["amount"]) for line in item["components"]] == [
      (str(roof), "Tak", 10_000),
      (str(frame), "Stomme", 4_000),
      (str(land), "Mark", 0),
    ]
    assert item["components"][0] == {
      "componentId": str(roof),
      "name": "Tak",
      "amount": 10_000,
      "openingAmount": 0,
      "openingDate": None,
      "registered": True,
    }
    assert (item["amount"], item["netBookValueAfter"]) == (14_000, 336_000)

    (line,) = (await commit(session, seed))["posted"]
    split = await session.execute(
      text("SELECT component_id, amount FROM depreciation_schedule_components WHERE schedule_id = CAST(:s AS uuid)"), {"s": line["scheduleId"]}
    )
    assert {row.component_id: row.amount for row in split} == {roof: 10_000, frame: 4_000, land: 0}

    # The next year continues from what each component was charged.
    (item,) = (await propose(session, seed, await year(session, seed, 2027)))["items"]
    assert (item["amount"], item["netBookValueAfter"]) == (14_000, 322_000)

  async def test_an_unknown_period_is_refused(self, session: AsyncSession, seed: Seeded) -> None:
    other = await seed_company(session)
    with pytest.raises(RuntimeError, match="Fiscal period not found"):
      await propose(session, seed, other.fiscal_period_id)
