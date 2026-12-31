"""Port of src/lib/pos-sales/__tests__/service.test.ts (14), against real rows. Accounted Connect answers through the transport
seam; the sandbox check reads company_settings itself while onboarding's is a stub."""

import json
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.common.dates import today_iso_stockholm
from api.models.user import User
from api.onboarding import service as onboarding_service
from api.tests.invoicing.conftest import upsert_settings
from api.tests.invoicing.owner_fakes import is_sandbox_company
from api.tests.ledger.conftest import insert_account, insert_entry, insert_period
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.tenancy.conftest import make_company
from api.tests.webshops.conftest import row
from api.tests.webshops.pos_day_model import pos_day, vat_group
from api.tests.webshops.pos_rows import insert_pos_connection, insert_pos_day
from api.webshop_orders import pos_service, pos_sync
from api.webshop_orders.pos_connect_client import PosConnectDeps
from api.webshop_orders.pos_sync import PosSyncResult
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

pytestmark = pytest.mark.asyncio

CONFIG = {"baseUrl": "https://connect.example.se", "key": "gnubok_ck_test_key_value_123456"}
PROVIDER = {"ref": "heynow", "displayName": "Heynow", "legalName": "Heynow AB", "portalUrl": None, "supportUrl": None, "accessRequestSv": "Mejla support"}
VENUE = "5550000000000001"
HANDLE = "pos_" + "h" * 43
CONNECTED = {
  "connectionHandle": HANDLE,
  "provider": PROVIDER,
  "venueRef": VENUE,
  "venueName": "Restaurang Exempel",
  "connectedAt": "2026-10-03T10:00:00Z",
}

type Answer = Callable[[str], httpx.Response]


class Desk:
  """The test user's company at the service, and the calls Connect got: (path, body, headers)."""

  def __init__(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.company, self.user, self._monkeypatch = session, company, user, monkeypatch
    self.calls: list[tuple[str, Any, dict[str, str]]] = []
    self.log = get_logger("test")
    self.connect(lambda path: pytest.fail(f"Connect was called: {path}"))

  def connect(self, answer: Answer, config: dict[str, str] | None = CONFIG) -> None:
    async def fetch(url: str, init: Any) -> httpx.Response:
      path = httpx.URL(url).path
      self.calls.append((path, json.loads(init["body"]), init["headers"]))
      return answer(path)

    self._monkeypatch.setattr(pos_service, "connect_deps", PosConnectDeps(fetch=fetch, config=config, configured=True))

  async def settings(self, **columns: Any) -> None:
    await upsert_settings(self.session, self.company, self.user.id, **columns)

  async def sandbox(self) -> UUID:
    """A demo company: is_sandbox is set at creation and never changes."""
    company = await make_company(self.session, self.user)
    await upsert_settings(self.session, company, self.user.id, org_number="556677-8899", is_sandbox=True)
    return company

  async def ask(self, operation: str, input_: dict[str, Any] | None = None, **options: Any) -> dict[str, Any]:
    """An operation without an acting user."""
    args = () if input_ is None else (input_,)
    return await getattr(pos_service, operation)(self.session, self.company, *args, log=self.log, **options)

  async def do(self, operation: str, input_: dict[str, Any], *, company: UUID | None = None, dry_run: bool = False) -> dict[str, Any]:
    return await getattr(pos_service, operation)(self.session, company or self.company, self.user.id, input_, dry_run=dry_run, log=self.log)

  async def connections(self) -> list[dict[str, Any]]:
    rows = await self.session.execute(text("SELECT * FROM pos_connections WHERE company_id = :c"), {"c": self.company})
    return [dict(r) for r in rows.mappings()]


@pytest_asyncio.fixture
async def desk(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> Desk:
  fake_if_stubbed(monkeypatch, onboarding_service, "is_sandbox_company", is_sandbox_company)
  desk = Desk(session, company, user, monkeypatch)
  await desk.settings(org_number="556677-8899")
  return desk


def refusal(outcome: dict[str, Any]) -> str:
  assert outcome["ok"] is False
  return outcome["code"]


class TestVenuesAndConnecting:
  async def test_asks_connect_with_the_company_id_and_its_ten_digit_organisation_number(self, desk: Desk) -> None:
    desk.connect(lambda _: httpx.Response(200, json={"venues": [], "providers": [PROVIDER], "serverTime": "now"}))
    outcome = await desk.ask("list_available_pos_venues")
    assert outcome["ok"]
    assert (outcome["data"]["org_number"], [p["ref"] for p in outcome["data"]["providers"]]) == ("5566778899", ["heynow"])
    [(path, body, headers)] = desk.calls
    assert (path, body, headers["X-Connector-Company"]) == ("/api/connect/pos/venues", {"orgNumber": "5566778899"}, str(desk.company))

  async def test_needs_an_organisation_number_and_says_connect_is_missing_when_there_is_no_key(self, desk: Desk) -> None:
    await desk.settings(org_number=None)
    await desk.session.execute(text("UPDATE companies SET org_number = NULL WHERE id = :c"), {"c": desk.company})
    assert refusal(await desk.ask("list_available_pos_venues")) == "POS_ORG_NUMBER_MISSING"
    await desk.settings(org_number="556677-8899")
    desk.connect(lambda _: httpx.Response(200), config=None)
    assert refusal(await desk.ask("list_available_pos_venues")) == "POS_CONNECT_UNCONFIGURED"

  async def test_connects_a_venue_the_handle_is_stored_server_side_and_the_first_fetch_is_due_at_once(
    self, desk: Desk, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    emitted: list[Any] = []

    async def emit(event: Any, *, session: Any) -> None:
      emitted.append((event.type, event.payload.to_wire()))

    monkeypatch.setattr(pos_service.event_bus, "emit", emit)
    desk.connect(lambda _: httpx.Response(200, json=CONNECTED))
    outcome = await desk.do("connect_pos_venue", {"provider": "heynow", "venue_ref": VENUE, "sync_from": "2026-09-30"})
    assert (outcome["ok"], outcome["created"]) == (True, True)
    [(path, body, _)] = desk.calls
    assert (path, body) == ("/api/connect/pos/connect", {"provider": "heynow", "venueRef": VENUE, "orgNumber": "5566778899"})
    [stored] = await desk.connections()
    # The new connection is announced once, ids only (the suggestion detectors listen).
    payload = {"connectionId": str(stored["id"]), "provider": "heynow", "userId": str(desk.user.id), "companyId": str(desk.company)}
    assert emitted == [("pos.connected", payload)]
    assert {key: stored[key] for key in ("provider", "provider_name", "venue_name", "connection_handle", "status", "sync_from", "created_by")} == {
      "provider": "heynow",
      "provider_name": "Heynow",
      "venue_name": "Restaurang Exempel",
      "connection_handle": HANDLE,
      "status": "active",
      "sync_from": date(2026, 9, 30),
      "created_by": desk.user.id,
    }
    assert stored["next_run_at"] <= datetime.now(UTC)
    # The member-facing view never carries the handle.
    assert "connection_handle" not in outcome["data"]["connection"]
    assert outcome["data"]["connection"]["sync_from"] == "2026-09-30"

  async def test_an_event_that_cannot_be_sent_changes_nothing_for_the_connection(self, desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    async def down(*_: Any, **__: Any) -> None:
      raise RuntimeError("bus down")

    monkeypatch.setattr(pos_service.event_bus, "emit", down)
    desk.connect(lambda _: httpx.Response(200, json=CONNECTED))
    assert (await desk.do("connect_pos_venue", {"provider": "heynow", "venue_ref": VENUE}))["ok"]
    assert len(await desk.connections()) == 1

  async def test_refuses_the_sandbox_a_duplicate_and_a_first_day_that_is_not_in_the_past(self, desk: Desk) -> None:
    venue = {"provider": "heynow", "venue_ref": "v"}
    assert refusal(await desk.do("connect_pos_venue", venue, company=await desk.sandbox())) == "POS_SANDBOX_BLOCKED"
    for sync_from in ("2999-01-01", "2026-02-30", today_iso_stockholm()):
      outcome = await desk.do("connect_pos_venue", {**venue, "sync_from": sync_from})
      assert (refusal(outcome), outcome["details"]) == ("POS_SYNC_FROM_INVALID", {"sync_from": sync_from})
    held = await insert_pos_connection(desk.session, desk.company, venue_ref="v")
    outcome = await desk.do("connect_pos_venue", venue)
    assert (refusal(outcome), outcome["details"]) == ("POS_ALREADY_CONNECTED", {"connection_id": str(held)})

  async def test_previews_without_calling_connect(self, desk: Desk) -> None:
    preview = {"provider": "heynow", "venue_ref": "v", "sync_from": "2026-09-30"}
    assert await desk.do("connect_pos_venue", preview, dry_run=True) == {"ok": True, "dryRun": True, "preview": preview}
    assert (desk.calls, await desk.connections()) == ([], [])

  async def test_a_venue_connected_meanwhile_is_released_at_connect(self, desk: Desk) -> None:
    """Connect answers a venue the company already holds under the same reference."""
    await insert_pos_connection(desk.session, desk.company, venue_ref=VENUE)
    desk.connect(lambda path: httpx.Response(200, json={"disconnected": True} if path.endswith("/disconnect") else CONNECTED))
    assert refusal(await desk.do("connect_pos_venue", {"provider": "heynow", "venue_ref": "other"})) == "POS_ALREADY_CONNECTED"
    assert [path for path, *_ in desk.calls] == ["/api/connect/pos/connect", "/api/connect/pos/disconnect"]
    assert len(await desk.connections()) == 1

  async def test_answers_connects_refusal_as_a_connect_failure_with_its_code(self, desk: Desk) -> None:
    desk.connect(lambda _: httpx.Response(409, json={"error": "x", "code": "CONNECTOR_POS_VENUE_TAKEN", "retryable": False}))
    outcome = await desk.do("connect_pos_venue", {"provider": "heynow", "venue_ref": "v"})
    assert (refusal(outcome), outcome["details"]) == ("POS_CONNECT_FAILED", {"connect_code": "CONNECTOR_POS_VENUE_TAKEN", "retryable": False})
    assert await desk.connections() == []


class TestDisconnecting:
  @pytest_asyncio.fixture
  async def connection(self, desk: Desk) -> UUID:
    return await insert_pos_connection(desk.session, desk.company, connection_handle=HANDLE)

  async def test_releases_the_venue_at_connect_and_ends_the_row_without_deleting_it(self, desk: Desk, connection: UUID) -> None:
    desk.connect(lambda _: httpx.Response(200, json={"disconnected": True}))
    outcome = await desk.do("disconnect_pos_connection", {"connection_id": str(connection)})
    assert outcome == {"ok": True, "data": {"connection_id": str(connection), "status": "disconnected"}}
    [(path, _, headers)] = desk.calls
    assert (path, headers["X-Connector-Connection"]) == ("/api/connect/pos/disconnect", HANDLE)
    stored = await row(desk.session, "pos_connections", connection)
    assert (stored["status"], stored["connection_handle"], stored["ended_by"]) == ("disconnected", None, desk.user.id)
    # Ending it again is no second call.
    assert (await desk.do("disconnect_pos_connection", {"connection_id": str(connection)}))["ok"]
    assert len(desk.calls) == 1

  async def test_ends_locally_with_a_warning_when_connect_cannot_be_reached(self, desk: Desk, connection: UUID) -> None:
    def unreachable(_: str) -> httpx.Response:
      raise httpx.ConnectError("fetch failed")

    desk.connect(unreachable)
    outcome = await desk.do("disconnect_pos_connection", {"connection_id": str(connection)})
    assert (outcome["ok"], [w["code"] for w in outcome["warnings"]]) == (True, ["POS_DISCONNECT_REMOTE_FAILED"])
    assert (await row(desk.session, "pos_connections", connection))["status"] == "disconnected"

  async def test_previews_without_calling_connect_and_refuses_another_companys_connection(self, desk: Desk, connection: UUID) -> None:
    preview = await desk.do("disconnect_pos_connection", {"connection_id": str(connection)}, dry_run=True)
    assert (preview["dryRun"], preview["preview"]["venue_name"], desk.calls) == (True, "Restaurang Exempel", [])
    for company, connection_id in ((uuid4(), str(connection)), (desk.company, "conn-1")):
      assert refusal(await desk.do("disconnect_pos_connection", {"connection_id": connection_id}, company=company)) == "POS_CONNECTION_NOT_FOUND"


class TestSettings:
  @pytest_asyncio.fixture
  async def connection(self, desk: Desk) -> UUID:
    return await insert_pos_connection(desk.session, desk.company)

  @staticmethod
  async def update(desk: Desk, connection: Any, settings: dict[str, Any], **options: Any) -> dict[str, Any]:
    return await desk.do("update_pos_sales_settings", {"connection_id": str(connection), "settings": settings}, **options)

  async def test_stores_the_merged_mapping_and_re_evaluates_the_waiting_days(self, desk: Desk, connection: UUID) -> None:
    exempt = {"sales": {"net": 112, "vat": 0, "gross": 112}, "vatGroups": [vat_group(0, 112, 0)]}
    waiting = await insert_pos_day(desk.session, desk.company, connection, pos_day(**exempt), status="needs_review")
    booked_day = pos_day(businessDate="2026-10-01", **exempt)
    period = await insert_period(desk.session, desk.company, desk.user.id)
    for account in ("1686", "2421"):
      await insert_account(desk.session, desk.company, desk.user.id, account)
    entry, *_ = await insert_entry(desk.session, desk.company, desk.user.id, period, (("1686", 112, 0), ("2421", 0, 112)))
    booked = await insert_pos_day(desk.session, desk.company, connection, booked_day, status="booked", journal_entry_id=entry, booked_at=datetime.now(UTC))

    dry = await self.update(desk, connection, {"revenue_accounts": {"0": "2421"}}, dry_run=True)
    assert dry["preview"]["settings"]["revenue_accounts"]["0"] == "2421"
    assert (await row(desk.session, "pos_connections", connection))["settings"] == {}

    outcome = await self.update(desk, connection, {"revenue_accounts": {"0": "2421"}})
    assert (outcome["ok"], outcome["data"]["reevaluated_days"]) == (True, 1)
    stored = (await row(desk.session, "pos_connections", connection))["settings"]
    assert (stored["revenue_accounts"], stored["max_rounding"]) == (outcome["data"]["settings"]["revenue_accounts"], 1)
    assert stored["revenue_accounts"]["0"] == "2421"
    judged = await row(desk.session, "pos_sales_days", waiting)
    assert (judged["status"], judged["review_reasons"]) == ("ready", [])
    assert (await row(desk.session, "pos_sales_days", booked))["status"] == "booked"

    await self.update(desk, connection, {"revenue_accounts": {"0": None}})
    judged = await row(desk.session, "pos_sales_days", waiting)
    assert (judged["status"], judged["review_reasons"]) == ("needs_review", [{"code": "vat_rate_unmapped", "params": {"rate": 0, "gross": 112}}])

  async def test_refuses_an_account_neither_in_the_chart_nor_in_bas_and_accepts_one_the_company_created(self, desk: Desk, connection: UUID) -> None:
    outcome = await self.update(desk, connection, {"tips_account": "2828"})
    assert (refusal(outcome), outcome["details"]) == ("POS_SETTINGS_ACCOUNT_UNKNOWN", {"accounts": ["2828"]})
    await insert_account(desk.session, desk.company, desk.user.id, "2828")
    assert (await self.update(desk, connection, {"tips_account": "2828"}))["ok"]

  async def test_refuses_a_malformed_patch_and_an_unknown_connection(self, desk: Desk, connection: UUID) -> None:
    outcome = await self.update(desk, connection, {"tips_account": "28"})
    assert (refusal(outcome), [i["path"] for i in outcome["details"]["issues"]]) == ("VALIDATION_ERROR", [["tips_account"]])
    for unknown in ("nope", uuid4()):
      assert refusal(await self.update(desk, unknown, {})) == "POS_CONNECTION_NOT_FOUND"


class TestReads:
  async def test_lists_connections_with_resolved_settings_and_days_with_numbers_as_numbers(self, desk: Desk) -> None:
    connection = await insert_pos_connection(desk.session, desk.company)
    await insert_pos_connection(desk.session, desk.company, status="disconnected")
    first = await insert_pos_day(desk.session, desk.company, connection)
    second = await insert_pos_day(desk.session, desk.company, connection, pos_day(businessDate="2026-10-01"), status="needs_review")

    outcome = await desk.ask("list_pos_connections")
    [listed] = outcome["data"]["connections"]
    assert (outcome["data"]["available"], listed["id"], listed["resolved_settings"]["tender_accounts"]["card"]) == (True, str(connection), "1686")
    assert "connection_handle" not in listed
    assert len((await desk.ask("list_pos_connections", include_ended=True))["data"]["connections"]) == 2

    days = (await desk.ask("list_pos_sales_days", {}))["data"]
    assert (days["total"], [d["id"] for d in days["days"]]) == (2, [str(second), str(first)])
    day = days["days"][1]
    assert (day["gross"], day["net"], day["vat"], day["review_reasons"], day["business_date"]) == (112, 100, 12, [], "2026-09-30")
    assert "day" not in day
    for filters, expected in (
      ({"to": "2026-09-30"}, [first]),
      ({"from": "2026-10-01"}, [second]),
      ({"status": "ready"}, [first]),
      ({"connection_id": str(uuid4())}, []),
    ):
      assert [d["id"] for d in (await desk.ask("list_pos_sales_days", filters))["data"]["days"]] == [str(id_) for id_ in expected]
    page = (await desk.ask("list_pos_sales_days", {"limit": 1, "offset": 1}))["data"]
    assert (page["total"], [d["id"] for d in page["days"]]) == (2, [str(first)])

  async def test_shows_a_day_with_its_proposal_and_what_it_waits_for(self, desk: Desk) -> None:
    connection = await insert_pos_connection(desk.session, desk.company)
    day_id = await insert_pos_day(desk.session, desk.company, connection, pos_day(issues=[{"code": "prepaid_present", "message": "Förbetalda belopp finns"}]))
    data = (await desk.ask("get_pos_sales_day", {"day_id": str(day_id)}))["data"]
    assert (data["day"]["id"], data["day"]["day"]["businessDate"]) == (str(day_id), "2026-09-30")
    assert set(data["connection"]) == {"id", "provider", "provider_name", "venue_ref", "venue_name", "status"}
    assert data["description"] == "Dagskassa 2026-09-30 Restaurang Exempel (Heynow)"
    lines = [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in data["proposal"]["lines"]]
    assert (lines, data["proposal"]["rounding_amount"]) == ([("1686", 112, 0), ("3002", 0, 100), ("2621", 0, 12)], 0)
    assert ([r["code"] for r in data["reasons"]], data["acknowledgeable"]) == (["provider_issue"], True)

  async def test_answers_an_unknown_day_as_not_found(self, desk: Desk) -> None:
    for day_id in ("nope", str(uuid4())):
      assert refusal(await desk.ask("get_pos_sales_day", {"day_id": day_id})) == "POS_DAY_NOT_FOUND"

  async def test_refuses_a_fetch_in_the_sandbox_of_a_day_that_does_not_exist_or_without_an_active_connection(self, desk: Desk) -> None:
    assert refusal(await desk.do("fetch_pos_sales_days", {})) == "POS_CONNECTION_NOT_FOUND"
    outcome = await desk.do("fetch_pos_sales_days", {"business_dates": ["2026-02-30"]})
    assert (refusal(outcome), outcome["details"]) == ("VALIDATION_ERROR", {"business_dates": ["2026-02-30"]})
    assert refusal(await desk.do("fetch_pos_sales_days", {}, company=await desk.sandbox())) == "POS_SANDBOX_BLOCKED"

  async def test_fetches_the_days_asked_for_from_each_active_connection(self, desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[tuple[Any, ...]] = []

    async def sync(_session: Any, connection_id: str, *, log: Any, dates: Any, connect: Any) -> PosSyncResult:
      asked.append((connection_id, dates, connect))
      return PosSyncResult(connection_id, "failed", fetched=["2026-09-30"], error_code="CONNECTOR_X", retryable=True)

    monkeypatch.setattr(pos_sync, "sync_pos_connection", sync)
    active = str(await insert_pos_connection(desk.session, desk.company))
    await insert_pos_connection(desk.session, desk.company, status="disconnected")
    outcome = await desk.do("fetch_pos_sales_days", {"business_dates": ["2026-09-30"]})
    assert asked == [(active, ["2026-09-30"], pos_service.connect_deps)]
    result = {"connectionId": active, "status": "failed", "fetched": ["2026-09-30"], "changed": [], "changedAfterBooking": []}
    assert outcome["data"]["results"] == [{**result, "errorCode": "CONNECTOR_X", "retryable": True}]
    dry = await desk.do("fetch_pos_sales_days", {"connection_id": active}, dry_run=True)
    assert dry["preview"] == {"connection_ids": [active], "business_dates": None}


class TestTheRoutesOverTheRealService:
  """tests/webshops/test_pos_routes.py doubles the service; here the answers go through the wire."""

  async def test_a_connection_its_mapping_and_its_day_as_json(self, desk: Desk, client: httpx.AsyncClient) -> None:
    connection = await insert_pos_connection(desk.session, desk.company)
    day_id = await insert_pos_day(desk.session, desk.company, connection)
    [listed] = (await client.get("/pos-sales/connections")).json()["data"]["connections"]
    assert (listed["id"], listed["resolved_settings"]["max_rounding"]) == (str(connection), 1)
    changed = await client.patch(f"/pos-sales/connections/{connection}/settings", json={"settings": {"max_rounding": 0.5}})
    assert (changed.status_code, changed.json()["data"]["settings"]["max_rounding"], changed.json()["data"]["reevaluated_days"]) == (200, 0.5, 1)
    assert (await row(desk.session, "pos_connections", connection))["settings"]["max_rounding"] == 0.5
    day = (await client.get(f"/pos-sales/days/{day_id}")).json()["data"]
    assert (day["day"]["gross"], day["proposal"]["lines"][0]["debit_amount"], day["reasons"]) == (112, 112, [])
    refused = await client.patch(f"/pos-sales/connections/{connection}/settings", json={"settings": {"tips_account": "2828"}})
    assert (refused.status_code, refused.json()["error"]["code"]) == (400, "POS_SETTINGS_ACCOUNT_UNKNOWN")
