"""dispose_asset and preview_asset_disposal: ports of src/lib/bokslut/assets/__tests__/asset-service.engine-input.test.ts
(5 cases) and the previewAssetDisposal case of asset-disposal-plan.test.ts, plus disposals booked end to end.

The engine-input cases record what a disposal hands the engine, call by call, against Accounted's committed fixture
(fixtures/asset_service.engine-input.json, copied verbatim). The register, the fiscal year and the business events are real
rows; only the engine's two calls are replaced, as the TS mocked them.
"""

import json
import re
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from api.agent.commit_scope import run_in_operation_commit
from api.assets import service as asset_rpc
from api.bookkeeping import engine
from api.bookkeeping.service import BookkeepingDatabaseError
from api.closing import service as closing
from api.closing.asset_disposal import AssetAlreadyDisposedError
from api.closing.asset_register import AssetNotFoundError
from api.closing.asset_service import preview_asset_disposal
from api.settings import settings
from api.tests.assets.pg_assets import commit_depreciation, insert_asset, insert_building, insert_component, insert_depreciation_draft, run
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.bookkeeping.engine_api05 import insert_accounts
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.bookkeeping.test_accruals_route_engine_input import events_of
from api.tests.fixtures.engine_input import event_inserts, event_links_of, left_out, record_engine_call, seed_recorded_company, without_event_links
from api.tests.fixtures.pg import Seeded, insert_cash_account, insert_fiscal_period, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent / "fixtures" / "asset_service.engine-input.json"
COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
FISCAL_PERIOD = "00000000-0000-4000-8000-00000000f001"
OPERATION = "00000000-0000-4000-8000-0000000a0b02"

EQUIPMENT = {
  "name": "Lastbil",
  "category": "equipment",
  "acquired": "2026-01-01",
  "cost": 60_000,
  "life": 60,
  "accounts": ("1220", "1229", "7832"),
  "components": [],
}
SALE = "a sale with 25 % moms, depreciated to the disposal day"
SCRAPPED = "scrapped (utrangering)"
JAMKNING = "a moms-free sale of an investeringsvara inside its adjustment period (jämkning)"
SCENARIOS: list[tuple[str, dict[str, Any], dict[str, Any]]] = [
  (SALE, {}, {"disposal_type": "sale", "disposed_at": "2026-06-30", "disposed_proceeds": 50_000, "vat_treatment": "standard_25"}),
  (
    SCRAPPED,
    {"name": "Kopiator", "acquired": "2026-02-01", "cost": 30_000, "life": 36},
    {"disposal_type": "scrap", "disposed_at": "2026-09-30", "disposed_proceeds": 0},
  ),
  (
    "a sale of a K3 asset with components, to another proceeds account, at a gain",
    {
      "name": "Produktionslinje",
      "category": "machinery",
      "cost": 120_000,
      "life": 120,
      "accounts": ("1210", "1219", "7831"),
      "components": [("Stomme", 80_000, 180), ("Styrsystem", 40_000, 60)],
    },
    {"disposal_type": "sale", "disposed_at": "2026-03-31", "disposed_proceeds": 150_000, "proceeds_account": "1940", "vat_treatment": "standard_25"},
  ),
  (
    JAMKNING,
    {"name": "Lager-maskin", "acquired": "2025-01-15", "cost": 250_000},
    {
      "disposal_type": "sale",
      "disposed_at": "2026-05-31",
      "disposed_proceeds": 180_000,
      "vat_treatment": "exempt",
      "jamkning_original_input_vat": 62_500,
      "jamkning_original_deduction_percent": 100,
    },
  ),
  (
    "a fully written-off asset scrapped for nothing: no verifikat",
    {"name": "Gammal skärm", "cost": 0, "life": 36},
    {"disposal_type": "scrap", "disposed_at": "2026-04-30", "disposed_proceeds": 0},
  ),
]


def asset_id(index: int) -> str:
  return f"00000000-0000-4000-8000-{index + 1:012d}"


async def seed_scenarios(session: AsyncSession) -> None:
  await seed_recorded_company(session, COMPANY, USER)
  await run(
    session,
    "INSERT INTO fiscal_periods (id, user_id, company_id, name, period_start, period_end) VALUES (:id, :u, :c, '2026', '2026-01-01', '2026-12-31')",
    id=FISCAL_PERIOD,
    u=USER,
    c=COMPANY,
  )
  for index, (_, overrides, _) in enumerate(SCENARIOS):
    asset = {**EQUIPMENT, **overrides}
    account, accumulated, expense = asset["accounts"]
    await run(
      session,
      """
        INSERT INTO assets (id, user_id, company_id, name, category, acquisition_date, acquisition_cost, salvage_value, useful_life_months,
                            depreciation_method, bas_asset_account, bas_accumulated_account, bas_expense_account)
        VALUES (:id, :u, :c, :name, :category, :acquired, :cost, 0, :life, 'linear', :asset, :accumulated, :expense)
      """,
      id=asset_id(index),
      u=USER,
      c=COMPANY,
      name=asset["name"],
      category=asset["category"],
      acquired=date.fromisoformat(asset["acquired"]),
      cost=asset["cost"],
      life=asset["life"],
      asset=account,
      accumulated=accumulated,
      expense=expense,
    )
    seed = Seeded(user_id=UUID(USER), company_id=UUID(COMPANY), fiscal_period_id=UUID(FISCAL_PERIOD))
    for sort, (component, cost, life) in enumerate(asset["components"]):
      await insert_component(session, seed, UUID(asset_id(index)), component, cost, life, sort=sort)


def in_numbers(value: Any) -> Any:
  """A recorded call as JSON carried it: the money as numbers, the ids as text."""
  return json.loads(json.dumps(value, default=lambda v: float(v) if isinstance(v, Decimal) else str(v)))


async def run_scenarios(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  out: list[dict[str, Any]] = []
  for index, (name, _, body) in enumerate(SCENARIOS):
    drafts: list[list[Any]] = []
    commits: list[list[Any]] = []

    async def draft(*args: Any, _calls: list[list[Any]] = drafts, _id: str = f"je-{index}", **kwargs: Any) -> dict[str, Any]:
      _calls.append([*left_out(args), *([kwargs] if kwargs else [])])
      return {"id": _id, "status": "draft"}

    async def commit(*args: Any, _calls: list[list[Any]] = commits) -> dict[str, Any] | None:
      _calls.append(list(args))
      return {"id": args[3], "status": "posted"} if args[3] else None

    monkeypatch.setattr(engine, "create_draft_entry", draft)
    monkeypatch.setattr(engine, "commit_asset_disposal", commit)
    given = {**body, "disposed_proceeds": Decimal(body["disposed_proceeds"]), "fiscal_period_id": FISCAL_PERIOD}
    with event_inserts((await session.connection()).sync_connection) as inserts:
      await closing.dispose_asset(session, UUID(COMPANY), UUID(USER), asset_id(index), given)
    out.append(
      {
        "name": name,
        "createDraftEntry": [in_numbers(record_engine_call(c)) for c in drafts],
        "commitAssetDisposal": [in_numbers(record_engine_call(c)) for c in commits],
        "event_writes": len(inserts),
      }
    )
  return out


async def recorded_events(session: AsyncSession, runs: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
  return [await events_of(session, [link["id"] for call in r["createDraftEntry"] for link in event_links_of(call)]) for r in runs]


class TestDisposeAssetEngineInput:
  @pytest.fixture
  def posting_events(self, monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
    return lambda mode: monkeypatch.setattr(settings, "POSTING_EVENTS", mode)

  async def test_hands_the_engine_exactly_what_it_handed_it_before_the_port(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, posting_events: Callable[[str], None]
  ) -> None:
    await seed_scenarios(session)
    posting_events("")
    runs = await run_scenarios(session, monkeypatch)
    assert [r.pop("event_writes") for r in runs] == [0] * len(SCENARIOS)
    # Accounted's fixture asset had its components only in the k3_components projection, which the database refuses without
    # the rows; with rows the commit also carries the year's charge per component.
    split = runs[2]["commitAssetDisposal"][0][5].pop("components")
    assert [part["amount"] for part in split] == [1_315, 1_973]
    assert runs == json.loads(FIXTURE.read_text(encoding="utf-8"))

  async def test_with_posting_events_shadow_drafts_with_only_the_link_added_and_commits_exactly_as_before(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, posting_events: Callable[[str], None]
  ) -> None:
    await seed_scenarios(session)
    posting_events("off")
    off = await run_scenarios(session, monkeypatch)
    posting_events("shadow")
    shadow = await run_scenarios(session, monkeypatch)
    for before, after, events in zip(off, shadow, await recorded_events(session, shadow), strict=True):
      assert [without_event_links(call) for call in after["createDraftEntry"]] == before["createDraftEntry"], after["name"]
      links = [link for call in after["createDraftEntry"] for link in event_links_of(call)]
      assert [(link["role"], link["onFailure"]) for link in links] == [("produced", "log")] * len(before["createDraftEntry"]), after["name"]
      assert after["commitAssetDisposal"] == before["commitAssetDisposal"], after["name"]
      # One event per verifikat: none for the disposal that books nothing.
      assert after["event_writes"] == len(events) == len(after["createDraftEntry"]), after["name"]
    assert shadow[-1]["event_writes"] == 0

  async def test_with_posting_events_shadow_a_refused_event_write_still_posts_with_exactly_the_off_calls(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, posting_events: Callable[[str], None]
  ) -> None:
    await seed_scenarios(session)
    posting_events("off")
    off = await run_scenarios(session, monkeypatch)
    await refuse_writes(session, "business_events")
    posting_events("shadow")
    refused = await run_scenarios(session, monkeypatch)
    assert [r.pop("event_writes") for r in refused] == [len(r["createDraftEntry"]) for r in refused]
    assert refused == [{key: value for key, value in r.items() if key != "event_writes"} for r in off]

  async def test_records_what_happened_in_business_terms(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, posting_events: Callable[[str], None]
  ) -> None:
    await seed_scenarios(session)
    posting_events("shadow")
    runs = await run_scenarios(session, monkeypatch)
    events = {r["name"]: found[0] for r, found in zip(runs, await recorded_events(session, runs), strict=True) if found}
    sale = events[SALE]
    expected = {
      "kind": "asset.disposed",
      "category": None,
      "occurred_on": "2026-06-30",
      "subject_type": "asset",
      "subject_id": asset_id(0),
      "party_type": None,
      "currency": "SEK",
      "amount": 50_000,
      "amount_sek": 50_000,
      "tax_amounts": [{"tax": "vat", "treatment": "standard_25", "amount_sek": 10_000}],
      "pending_operation_id": None,
      "jurisdiction": "SE",
    }
    assert {key: sale[key] for key in expected} == expected
    assert (sale["evidence"]["direction"], sale["evidence"]["link_basis"]) == ("in", "user_created")
    assert re.match(r"^se\.asset-disposal@", sale["mapping_version"])
    # A scrapping brings no money in: amount 0, no direction, no moms.
    scrapped = events[SCRAPPED]
    assert (scrapped["kind"], scrapped["amount"], scrapped["tax_amounts"]) == ("asset.disposed", 0, [])
    assert scrapped["evidence"]["link_basis"] == "user_created"
    assert "direction" not in scrapped["evidence"]
    adjusted = events[JAMKNING]
    assert (adjusted["amount"], adjusted["tax_amounts"], adjusted["evidence"]["direction"]) == (180_000, [], "in")

  @pytest.mark.needs_stub("api.agent.commit_scope.run_in_operation_commit")
  async def test_names_the_staged_operation_inside_its_approval(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, posting_events: Callable[[str], None]
  ) -> None:
    await seed_scenarios(session)
    posting_events("shadow")
    runs = await run_in_operation_commit(OPERATION, lambda: run_scenarios(session, monkeypatch))
    events = [event for found in await recorded_events(session, runs) for event in found]
    assert len(events) == len(SCENARIOS) - 1
    for event in events:
      assert event["pending_operation_id"] == OPERATION
      assert event["evidence"]["link_basis"] == "agent_proposed_user_approved"
      assert event["evidence"]["link_evidence"]["pending_operation_id"] == OPERATION


class TestDisposal:
  """The whole door against the real engine and the real commit_asset_disposal."""

  @pytest.fixture(autouse=True)
  def _owners(self, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_engine_owner_stubs(monkeypatch)

  async def books(self, session: AsyncSession, *accounts: str) -> Seeded:
    seed = await seed_company(session)
    await insert_accounts(session, seed.company_id, seed.user_id, *accounts)
    return seed

  def scrap(self, seed: Seeded, **overrides: Any) -> dict[str, Any]:
    given = {"disposal_type": "scrap", "disposed_at": "2026-06-30", "disposed_proceeds": Decimal(0), "fiscal_period_id": str(seed.fiscal_period_id)}
    return {**given, **overrides}

  async def lines(self, session: AsyncSession, entry_id: str) -> dict[str, Decimal]:
    rows = await session.execute(
      text("SELECT account_number, sum(debit_amount - credit_amount) AS amount FROM journal_entry_lines WHERE journal_entry_id = CAST(:e AS uuid) GROUP BY 1"),
      {"e": entry_id},
    )
    return {row.account_number: row.amount for row in rows}

  async def statuses(self, session: AsyncSession, seed: Seeded) -> list[str]:
    return list((await session.execute(text("SELECT status FROM journal_entries WHERE company_id = :c"), {"c": seed.company_id})).scalars())

  async def test_the_preview_shows_the_primary_bank_account_when_no_account_is_picked(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    await insert_cash_account(session, seed.company_id, ledger_account="1931", is_primary=True)
    asset = await insert_asset(session, seed)
    sale = self.scrap(seed, disposal_type="sale", disposed_proceeds=Decimal(100_000), vat_treatment="standard_25")
    shown = await preview_asset_disposal(session, seed.company_id, str(asset), sale)
    assert ("1931", 100_000) in [(line["account_number"], line["debit_amount"]) for line in shown["plan"]["lines"]]
    picked = await preview_asset_disposal(session, seed.company_id, str(asset), {**sale, "proceeds_account": "1940"})
    assert "1940" in [line["account_number"] for line in picked["plan"]["lines"]]
    assert await self.statuses(session, seed) == []

  async def test_a_sale_posts_one_voucher_and_the_register_with_it(self, session: AsyncSession) -> None:
    seed = await self.books(session, "7832", "1229", "1220", "1930", "2611", "7973")
    asset = await insert_asset(session, seed)
    sale = self.scrap(seed, disposal_type="sale", disposed_proceeds=Decimal(50_000), vat_treatment="standard_25", proceeds_account="1930")
    preview = await preview_asset_disposal(session, seed.company_id, str(asset), sale)
    result = await closing.dispose_asset(session, seed.company_id, seed.user_id, str(asset), sale)
    entry = result["disposal_entry"]
    assert (entry["status"], entry["voucher_number"], entry["description"]) == ("posted", 1, "Avyttring av tillgång: Machine")
    booked = await self.lines(session, entry["id"])
    assert (booked["1220"], booked["1930"], booked["2611"], booked["1229"]) == (-100_000, 50_000, -10_000, 0)
    assert booked["7973"] == -result["gain_or_loss"]
    assert sum(booked.values()) == 0
    disposed = result["asset"]
    assert (disposed["disposed_at"], disposed["disposal_type"], disposed["disposed_proceeds"]) == ("2026-06-30", "sale", 50_000)
    assert (disposed["disposal_journal_entry_id"], result["gain_or_loss"]) == (entry["id"], preview["plan"]["gain_or_loss"])
    with pytest.raises(AssetAlreadyDisposedError):
      await closing.dispose_asset(session, seed.company_id, seed.user_id, str(asset), sale)

  async def test_a_component_asset_leaves_with_what_each_component_carries(self, session: AsyncSession) -> None:
    seed = await self.books(session, "7821", "1119", "1110", "7972")
    building = await insert_building(session, seed, cost=300_000, life=60)
    roof = await insert_component(session, seed, building, "Tak", 100_000, 120, sort=0)
    frame = await insert_component(session, seed, building, "Stomme", 200_000, 600, sort=1)
    entry = await insert_depreciation_draft(session, seed)
    splits = [
      {"component_id": str(roof), "amount": 15_000, "expected_opening_amount": 0, "expected_opening_date": None},
      {"component_id": str(frame), "amount": 5_000, "expected_opening_amount": 0, "expected_opening_date": None},
    ]
    await asset_rpc.commit_asset_depreciation(session, seed.company_id, str(building), str(entry), str(seed.fiscal_period_id), 20_000, 0, None, splits)
    next_year = await insert_fiscal_period(session, seed.user_id, seed.company_id, period_start=date(2027, 1, 1), period_end=date(2027, 12, 31), name="2027")
    given = self.scrap(seed, disposed_at="2027-06-30", fiscal_period_id=str(next_year), jamkning_original_input_vat=0, jamkning_original_deduction_percent=0)

    result = await closing.dispose_asset(session, seed.company_id, seed.user_id, str(building), given)
    booked = await self.lines(session, result["disposal_entry"]["id"])
    # 2026 was posted at 15 000 and 5 000; what is left is spread over the 9 and 49 years left, 181 days of it.
    assert booked["7821"] == 4_683 + 1_973
    assert (booked["1110"], booked["1119"]) == (-300_000, 20_000)
    assert result["gain_or_loss"] == -(300_000 - 20_000 - booked["7821"])
    assert result["disposal_entry"]["notes"] == "K3-komponenter: Tak (100000 kr / 120 mån); Stomme (200000 kr / 600 mån)"
    split = await session.execute(
      text("SELECT count(*), sum(amount) FROM depreciation_schedule_components WHERE component_id = ANY(:ids)"), {"ids": [roof, frame]}
    )
    assert tuple(split.one()) == (4, 20_000 + booked["7821"])

  async def test_books_nothing_for_an_asset_without_value_scrapped_for_nothing(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    asset = await insert_asset(session, seed)
    await run(session, "UPDATE assets SET acquisition_cost = 0 WHERE id = :a", a=asset)
    result = await closing.dispose_asset(session, seed.company_id, seed.user_id, str(asset), self.scrap(seed))
    assert (result["disposal_entry"], result["asset"]["disposed_at"], result["gain_or_loss"]) == (None, "2026-06-30", 0)
    assert await self.statuses(session, seed) == []

  async def test_a_refused_commit_cancels_the_draft_and_leaves_the_asset(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    seed = await self.books(session, "7832", "1229", "1220", "7973")
    asset = await insert_asset(session, seed)
    await refuse_writes(session, "assets")
    with pytest.raises(BookkeepingDatabaseError):
      await closing.dispose_asset(session, seed.company_id, seed.user_id, str(asset), self.scrap(seed))
    assert await self.statuses(session, seed) == ["cancelled"]
    assert (await session.execute(text("SELECT disposed_at FROM assets WHERE id = :a"), {"a": asset})).scalar_one() is None

  async def test_refuses_what_the_year_already_closed_over(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    asset = await insert_asset(session, seed)
    await commit_depreciation(session, seed, asset, await insert_depreciation_draft(session, seed))
    refusals: list[tuple[dict[str, Any], str]] = [({}, "current_depreciation_mismatch"), ({"fiscal_period_id": str(asset)}, "Fiscal period not found")]
    for overrides, message in refusals:
      with pytest.raises(Exception, match=message):
        await closing.dispose_asset(session, seed.company_id, seed.user_id, str(asset), self.scrap(seed, **overrides))
    with pytest.raises(AssetNotFoundError):
      await closing.dispose_asset(session, seed.company_id, seed.user_id, str(seed.fiscal_period_id), self.scrap(seed))
