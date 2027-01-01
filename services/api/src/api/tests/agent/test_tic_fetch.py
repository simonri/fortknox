"""Port of src/lib/agent/composer/__tests__/tic-fetch.test.ts, over the company's own row."""

import asyncio
import json
from typing import Any

import pytest
import pytest_asyncio
from api.agent.composer import tic_fetch
from api.agent.composer.tic_fetch import TicSnapshotResult, ensure_tic_snapshot
from api.bookkeeping.fiscal_year_reopen import FISCAL_YEAR_REOPEN_REGISTRY_KEYS
from api.integrations.registry import extension_registry
from api.integrations.types import Extension
from api.tests.agent.conftest import Calls
from api.tests.fixtures.pg import Seeded, insert_user
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ORG = "5560125790"
SOLE_TRADER = "0201011236"


class Company:
  def __init__(self, session: AsyncSession, tenant: Seeded, service: Calls) -> None:
    self.session, self.tenant, self.service = session, tenant, service

  async def has(self, snapshot: dict[str, Any] | None, hours_ago: float | None = None, org_number: str | None = ORG) -> None:
    await self.session.execute(
      text("""
        UPDATE companies SET org_number = :org, tic_snapshot = CAST(:snapshot AS jsonb),
               tic_snapshot_fetched_at = clock_timestamp() - make_interval(secs => :seconds)
         WHERE id = :id
      """),
      {
        "id": self.tenant.company_id,
        "org": org_number,
        "snapshot": None if snapshot is None else json.dumps(snapshot),
        "seconds": None if hours_ago is None else hours_ago * 3600.0,
      },
    )

  async def stored(self) -> tuple[Any, bool]:
    """The snapshot on the row, and whether it was fetched just now."""
    row = await self.session.execute(
      text("SELECT tic_snapshot, tic_snapshot_fetched_at > clock_timestamp() - interval '1 minute' FROM companies WHERE id = :id"),
      {"id": self.tenant.company_id},
    )
    snapshot, fresh = row.one()
    return snapshot, bool(fresh)

  async def ensure(self, **options: Any) -> TicSnapshotResult:
    return await ensure_tic_snapshot(self.session, self.tenant.user_id, self.tenant.company_id, **options)


@pytest_asyncio.fixture
async def company(session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> Company:
  """The tenant's company, with the TIC integration's profile service as the registry hands it to core."""
  service = Calls()
  tic = Extension(id="tic", name="TIC", version="1", services={"fetchCompanyProfile": service})
  monkeypatch.setattr(extension_registry, "get_all", lambda: [tic])
  return Company(session, tenant, service)


class TestCacheHit:
  async def test_returns_a_fresh_snapshot_without_asking(self, company: Company) -> None:
    cached = {"statuses": [], "companyName": "Cached AB"}
    await company.has(cached, hours_ago=0.02)
    assert await company.ensure() == TicSnapshotResult(cached, "cached")
    assert company.service.seen == []

  async def test_keeps_a_v1_snapshot_unless_told_to_upgrade(self, company: Company) -> None:
    await company.has({"companyName": "V1 AB"}, hours_ago=0.02)
    assert await company.ensure() == TicSnapshotResult({"companyName": "V1 AB"}, "cached")
    assert company.service.seen == []


class TestRefetch:
  async def test_fetches_and_stores_when_there_is_no_snapshot(self, company: Company) -> None:
    profile = {"statuses": [], "companyName": "Fresh AB", "turnover": 12.5}
    company.service.result = profile
    await company.has(None)
    assert await company.ensure() == TicSnapshotResult(profile, "fetched")
    assert company.service.seen == [((ORG, {"purpose": "profile"}), {})]
    assert await company.stored() == (profile, True)

  async def test_refetches_after_a_week(self, company: Company) -> None:
    company.service.result = {"statuses": [], "companyName": "Fresh AB"}
    await company.has({"statuses": [], "companyName": "Old AB"}, hours_ago=8 * 24)
    assert await company.ensure(purpose="refresh") == TicSnapshotResult({"statuses": [], "companyName": "Fresh AB"}, "fetched")
    assert company.service.seen == [((ORG, {"purpose": "refresh"}), {})]

  async def test_upgrades_a_fresh_v1_snapshot_when_told_to(self, company: Company) -> None:
    company.service.result = {"statuses": [], "companyName": "V2 AB"}
    await company.has({"companyName": "V1 AB"}, hours_ago=0)
    assert (await company.ensure(upgrade_v1=True)).source == "fetched"
    assert len(company.service.seen) == 1


class TestRequiredKeys:
  async def test_refetches_a_fresh_snapshot_that_lacks_one(self, company: Company) -> None:
    profile = {"statuses": [], "financialReports": [], "financialReportsComplete": True}
    company.service.result = profile
    await company.has({"statuses": [], "financialReports": []}, hours_ago=0)
    assert await company.ensure(require_keys=["financialReportsComplete"]) == TicSnapshotResult(profile, "fetched")

  async def test_keeps_a_fresh_snapshot_that_has_them(self, company: Company) -> None:
    await company.has({"statuses": [], "financialReports": [], "financialReportsComplete": False}, hours_ago=0)
    assert (await company.ensure(require_keys=["financialReportsComplete"])).source == "cached"
    assert company.service.seen == []


class TestDegraded:
  async def test_answers_nothing_for_a_company_the_user_does_not_belong_to(self, company: Company) -> None:
    await company.has({"statuses": []}, hours_ago=0)
    stranger = await insert_user(company.session)
    assert await ensure_tic_snapshot(company.session, stranger, company.tenant.company_id) == TicSnapshotResult(None, "fallback", "unavailable")
    assert company.service.seen == []

  async def test_takes_the_number_from_the_settings_when_the_company_has_none(self, company: Company) -> None:
    company.service.result = {"statuses": [], "companyName": "EF Person"}
    await company.has(None, org_number=None)
    await company.session.execute(
      text("INSERT INTO company_settings (company_id, org_number) VALUES (:c, :org) ON CONFLICT (company_id) DO UPDATE SET org_number = :org"),
      {"c": company.tenant.company_id, "org": "8001011231"},
    )
    assert (await company.ensure()).source == "fetched"
    assert company.service.seen == [(("8001011231", {"purpose": "profile"}), {})]

  async def test_answers_nothing_without_a_number(self, company: Company) -> None:
    await company.has(None, org_number=None)
    assert await company.ensure() == TicSnapshotResult(None, "fallback", "unavailable")
    assert company.service.seen == []

  async def test_keeps_the_stale_snapshot_when_tic_has_no_such_company(self, company: Company) -> None:
    await company.has({"companyName": "Stale AB"}, hours_ago=8 * 24)
    assert await company.ensure() == TicSnapshotResult({"companyName": "Stale AB"}, "fallback", "not_found")

  async def test_keeps_the_stale_snapshot_when_the_fetch_raises(self, company: Company) -> None:
    company.service.result = RuntimeError("ECONNREFUSED")
    await company.has({"companyName": "Stale AB"}, hours_ago=8 * 24)
    assert await company.ensure() == TicSnapshotResult({"companyName": "Stale AB"}, "fallback", "unavailable")
    assert await company.stored() == ({"companyName": "Stale AB"}, False)

  async def test_a_plain_member_gets_the_profile_without_storing_it(self, company: Company) -> None:
    company.service.result = {"statuses": []}
    await company.has(None)
    await company.session.execute(text("UPDATE company_members SET role = 'member' WHERE company_id = :c"), {"c": company.tenant.company_id})
    assert await company.ensure() == TicSnapshotResult({"statuses": []}, "fetched")
    assert await company.stored() == (None, False)

  async def test_a_profile_that_cannot_be_stored_still_answers(self, company: Company) -> None:
    company.service.result = {"companyName": "Noll\x00 AB"}
    await company.has(None)
    assert await company.ensure() == TicSnapshotResult({"companyName": "Noll\x00 AB"}, "fetched")
    assert await company.stored() == (None, False)


class TestNoProvider:
  async def test_returns_the_cache_when_tic_is_not_enabled(self, company: Company, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(extension_registry, "get_all", list)
    await company.has({"companyName": "Stale AB"}, hours_ago=8 * 24)
    assert await company.ensure() == TicSnapshotResult({"companyName": "Stale AB"}, "fallback", "unavailable")
    assert await company.stored() == ({"companyName": "Stale AB"}, False)

  async def test_stops_waiting_at_the_timeout_and_lets_the_paid_fetch_finish(self, company: Company) -> None:
    release, finished = asyncio.Event(), asyncio.Event()

    async def slow() -> dict[str, Any]:
      await release.wait()
      finished.set()
      return {}

    company.service.result = lambda *_: slow()
    await company.has(None)
    assert await company.ensure(timeout_ms=10) == TicSnapshotResult(None, "fallback", "unavailable")
    release.set()
    await asyncio.wait_for(finished.wait(), 1)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert not tic_fetch._abandoned


class TestIncompleteSections:
  async def test_reuses_an_incomplete_snapshot_for_an_hour_then_asks_again(self, company: Company) -> None:
    cached = {"statuses": [], "representatives": [], "incompleteSections": ["representatives", "statuses"]}
    await company.has(cached, hours_ago=0.5)
    assert (await company.ensure()).source == "cached"
    assert company.service.seen == []
    complete = {"statuses": [{"code": "isActive"}], "representatives": [{"name": "Anna"}], "incompleteSections": []}
    company.service.result = complete
    await company.has(cached, hours_ago=2)
    assert await company.ensure() == TicSnapshotResult(complete, "fetched")

  async def test_keeps_a_complete_snapshot_for_the_full_week(self, company: Company) -> None:
    await company.has({"statuses": [], "incompleteSections": []}, hours_ago=48)
    assert (await company.ensure()).source == "cached"
    assert company.service.seen == []

  async def refetched(self, company: Company, previous: dict[str, Any], partial: dict[str, Any], org_number: str = ORG) -> dict[str, Any]:
    """What a refetch answering `partial` leaves on the row, which is what it returns."""
    company.service.result = partial
    await company.has(previous, org_number=org_number)
    result = await company.ensure()
    assert result.snapshot is not None
    assert (result.source, await company.stored()) == ("fetched", (result.snapshot, True))
    return result.snapshot

  async def test_keeps_the_last_answered_board_and_statuses(self, company: Company) -> None:
    previous = {
      "orgNumber": ORG,
      "companyName": "Old AB",
      "statuses": [{"code": "isActive"}],
      "board": {"numberOfBoardMembers": 2},
      "representatives": [{"name": "Anna"}],
      "payrolls": [],
      "incompleteSections": [],
    }
    partial = {
      "orgNumber": ORG,
      "companyName": "New AB",
      "statuses": [],
      "board": None,
      "representatives": [],
      "payrolls": [],
      "incompleteSections": ["board", "representatives", "statuses", "payrolls"],
    }
    # An empty previous value is no answer to keep: it stays missing.
    assert await self.refetched(company, previous, partial) == {**previous, "companyName": "New AB", "incompleteSections": ["payrolls"]}

  async def test_does_not_keep_a_section_the_previous_snapshot_lacked_too(self, company: Company) -> None:
    previous = {"orgNumber": ORG, "statuses": [{"code": "old"}], "incompleteSections": ["statuses"]}
    partial = {"orgNumber": ORG, "statuses": [], "incompleteSections": ["statuses"]}
    assert await self.refetched(company, previous, partial) == partial

  @pytest.mark.parametrize("reports", [[{"periodEnd": "2025-12-31", "isInterimReport": False}], []], ids=["a known report", "no report"])
  async def test_never_carries_a_key_the_closed_year_reopen_gate_reads(self, company: Company, reports: list[Any]) -> None:
    gate_keys = list(dict.fromkeys([*FISCAL_YEAR_REOPEN_REGISTRY_KEYS, "financialReports", "financialReportsComplete"]))
    answered = {"financialReports": reports, "financialReportsComplete": True}
    unanswered = {"financialReports": [], "financialReportsComplete": False}
    # A section no gate reads is still carried, so the test cannot pass by carrying nothing.
    previous = {
      "orgNumber": ORG,
      "other": [{"answered": True}],
      "incompleteSections": [],
      **{key: answered.get(key, [{"answeredBy": "the previous fetch"}]) for key in gate_keys},
    }
    partial = {"orgNumber": ORG, "other": [], "incompleteSections": [*gate_keys, "other"], **{key: unanswered.get(key) for key in gate_keys}}
    assert await self.refetched(company, previous, partial) == {**partial, "other": [{"answered": True}], "incompleteSections": gate_keys}

  async def test_takes_nothing_from_a_snapshot_of_another_firm(self, company: Company) -> None:
    previous = {"orgNumber": "5566778899", "board": {"numberOfBoardMembers": 3}, "representatives": [{"name": "Someone Else"}], "incompleteSections": []}
    partial = {"orgNumber": ORG, "board": None, "representatives": [], "incompleteSections": ["board", "representatives"]}
    assert await self.refetched(company, previous, partial) == partial

  async def test_takes_nothing_from_another_registration_of_the_same_sole_trader(self, company: Company) -> None:
    previous = {
      "orgNumber": "2002010112360001",
      "statuses": [{"code": "deregistered", "isCeased": True}],
      "fiscalYear": {"startMonthDay": "05-01", "endMonthDay": "04-30"},
      "payrolls": [{"periodEnd": "2012-12-31", "numberOfEmployees": 3}],
      "incompleteSections": [],
    }
    partial = {
      "orgNumber": "2002010112360002",
      "statuses": [],
      "fiscalYear": None,
      "payrolls": [],
      "incompleteSections": ["statuses", "fiscalYear", "payrolls"],
    }
    assert await self.refetched(company, previous, partial, SOLE_TRADER) == partial

  async def test_keeps_the_sections_of_the_same_sole_trader_registration(self, company: Company) -> None:
    previous = {"orgNumber": "2002010112360002", "statuses": [{"code": "isActive"}], "incompleteSections": []}
    partial = {"orgNumber": "2002010112360002", "statuses": [], "incompleteSections": ["statuses"]}
    assert await self.refetched(company, previous, partial, SOLE_TRADER) == previous
