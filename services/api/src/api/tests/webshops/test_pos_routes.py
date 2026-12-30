"""Ports of the point-of-sale route tests: src/app/api/pos-sales/__tests__/routes.test.ts (8), clearing-balance/__tests__/route.test.ts
(4), days/[id]/report/__tests__/route.test.ts (3) and cron/__tests__/route.test.ts (4 of 5: a cron is an actor, there is no
CRON_SECRET to refuse).

The rules are tested with their services (test_pos_book_day, and the ports of service and sync in webshops.api.06 part 2 and
webshops.api.07); here a recorder stands in for each, as the TS mocked them, and the envelopes are read. The report reads real
rows."""

import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.auth import rate_limit_http
from api.common.cron_context import CronContext
from api.models.user import User
from api.tests.invoicing.conftest import upsert_settings
from api.tests.ledger.conftest import anonymous, insert_account, insert_entry, insert_period
from api.tests.webshops.conftest import cron_context
from api.tests.webshops.pos_day_model import pos_day, restaurant_day
from api.tests.webshops.pos_rows import SHA, insert_pos_connection, insert_pos_day
from api.webshop_orders import jobs, pos_book_day, pos_clearing_balance, pos_connect_client, pos_day_report, pos_endpoints, pos_service, pos_sync
from api.webshop_orders.pos_sync import PosSyncResult
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

ID = "550e8400-e29b-41d4-a716-446655440000"
SERVICE = (
  "list_pos_connections",
  "list_available_pos_venues",
  "connect_pos_venue",
  "disconnect_pos_connection",
  "update_pos_sales_settings",
  "list_pos_sales_days",
  "get_pos_sales_day",
  "fetch_pos_sales_days",
)


class Double:
  """A service function: answers `answer` and records the arguments after the session."""

  def __init__(self) -> None:
    self.answer: Any = {"ok": True, "data": {}}
    self.calls: list[tuple[Any, ...]] = []
    self.kwargs: list[dict[str, Any]] = []

  async def __call__(self, _session: Any, *args: Any, **kwargs: Any) -> Any:
    self.calls.append(tuple(str(a) if isinstance(a, UUID) else a for a in args))
    self.kwargs.append(kwargs)
    return self.answer


class Services:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.doubles = {name: Double() for name in (*SERVICE, "book_pos_sales_day", "get_pos_clearing_balance")}
    self.queued: list[tuple[Any, ...]] = []
    for name in SERVICE:
      monkeypatch.setattr(pos_service, name, self.doubles[name])
    monkeypatch.setattr(pos_book_day, "book_pos_sales_day", self.doubles["book_pos_sales_day"])
    monkeypatch.setattr(pos_clearing_balance, "get_pos_clearing_balance", self.doubles["get_pos_clearing_balance"])
    monkeypatch.setattr(pos_endpoints, "enqueue_job", lambda *job: self.queued.append(job))

  def __getitem__(self, name: str) -> Double:
    return self.doubles[name]

  @property
  def called(self) -> list[str]:
    return [name for name, double in self.doubles.items() if double.calls]


@pytest.fixture
def svc(monkeypatch: pytest.MonkeyPatch) -> Iterator[Services]:
  # The limiter's Redis client belongs to the event loop of the test that made it.
  rate_limit_http.reset_for_tests()
  yield Services(monkeypatch)
  rate_limit_http.reset_for_tests()


ROUTES: list[tuple[str, str, Any]] = [
  ("GET", "/pos-sales/connections", None),
  ("POST", "/pos-sales/connections", {"provider": "heynow", "venue_ref": "v"}),
  ("POST", f"/pos-sales/connections/{ID}/disconnect", None),
  ("PATCH", f"/pos-sales/connections/{ID}/settings", {"settings": {}}),
  ("GET", "/pos-sales/venues", None),
  ("GET", "/pos-sales/days", None),
  ("GET", f"/pos-sales/days/{ID}", None),
  ("GET", f"/pos-sales/days/{ID}/report", None),
  ("POST", f"/pos-sales/days/{ID}/book", {}),
  ("POST", "/pos-sales/fetch", {}),
  ("GET", "/pos-sales/clearing-balance", None),
]


@pytest.mark.usefixtures("company")
class TestPosSalesRoutes:
  @pytest.mark.parametrize(("method", "url", "body"), ROUTES)
  async def test_answers_401_without_a_session_on_every_route(self, app: FastAPI, svc: Services, method: str, url: str, body: Any) -> None:
    response = await anonymous(app, method, url, **({} if body is None else {"json": body}))
    assert response.status_code == 401
    assert svc.called == []

  @pytest.mark.parametrize(
    ("method", "url", "body"),
    [
      ("POST", "/pos-sales/connections", {"provider": "heynow"}),
      ("POST", "/pos-sales/connections", {"provider": "heynow", "venue_ref": "v", "sync_from": "30/9"}),
      ("PATCH", f"/pos-sales/connections/{ID}/settings", {"settings": {"tips_account": "28"}}),
      ("PATCH", f"/pos-sales/connections/{ID}/settings", {"settings": {"auto_book": True}}),
      ("GET", "/pos-sales/days?status=draft", None),
      ("POST", f"/pos-sales/days/{ID}/book", {"expected_raw_sha256": "short"}),
      ("POST", "/pos-sales/fetch", {"business_dates": []}),
      ("GET", "/pos-sales/clearing-balance?as_of=2026-13-45", None),
    ],
  )
  async def test_answers_400_for_malformed_input_before_any_service_runs(
    self, client: httpx.AsyncClient, svc: Services, method: str, url: str, body: Any
  ) -> None:
    response = await client.request(method, url, **({} if body is None else {"json": body}))
    assert response.status_code == 400
    assert svc.called == []

  async def test_answers_404_for_a_day_or_a_connection_the_company_does_not_have(self, client: httpx.AsyncClient, svc: Services) -> None:
    svc["get_pos_sales_day"].answer = svc["book_pos_sales_day"].answer = {"ok": False, "code": "POS_DAY_NOT_FOUND"}
    svc["disconnect_pos_connection"].answer = {"ok": False, "code": "POS_CONNECTION_NOT_FOUND"}
    day = await client.get(f"/pos-sales/days/{ID}")
    assert (day.status_code, day.json()["error"]["code"]) == (404, "POS_DAY_NOT_FOUND")
    assert (await client.post(f"/pos-sales/days/{ID}/book", json={})).status_code == 404
    assert (await client.post(f"/pos-sales/connections/{ID}/disconnect")).status_code == 404

  async def test_books_a_day_for_the_active_company_pinning_the_reviewed_version(
    self, client: httpx.AsyncClient, svc: Services, company: UUID, user: User
  ) -> None:
    data = {"journal_entry_id": "je-1", "voucher_series": "F", "voucher_number": 12, "business_date": "2026-09-30", "gross": Decimal(112)}
    warnings = [{"code": "UNDERLAG_MISSING", "message": "Saknas"}]
    svc["book_pos_sales_day"].answer = {"ok": True, "created": True, "data": data, "warnings": warnings}
    response = await client.post(f"/pos-sales/days/{ID}/book", json={"expected_raw_sha256": SHA, "acknowledge_issues": True})
    assert (response.status_code, response.json()) == (200, {"data": {**data, "gross": 112}, "warnings": warnings})
    assert svc["book_pos_sales_day"].calls == [(str(company), str(user.id), {"day_id": ID, "expected_raw_sha256": SHA, "acknowledge_issues": True})]

  async def test_maps_a_refused_booking_to_its_status_and_code(self, client: httpx.AsyncClient, svc: Services) -> None:
    svc["book_pos_sales_day"].answer = {"ok": False, "code": "POS_DAY_CHANGED", "details": {"raw_sha256": "b" * 64}}
    response = await client.post(f"/pos-sales/days/{ID}/book", json={})
    assert (response.status_code, response.json()["error"]["code"]) == (409, "POS_DAY_CHANGED")

  async def test_connects_a_venue_answers_201_and_queues_the_first_fetch(self, client: httpx.AsyncClient, svc: Services) -> None:
    body = {"provider": "heynow", "venue_ref": "5550000000000001", "sync_from": "2026-09-30"}
    svc["connect_pos_venue"].answer = {"ok": True, "created": True, "data": {"connection": {"id": "conn-1", "venue_name": "Restaurang Exempel"}}}
    response = await client.post("/pos-sales/connections", json=body)
    assert (response.status_code, response.json()["data"]["connection"]["id"]) == (201, "conn-1")
    assert svc["connect_pos_venue"].calls[0][2] == body
    assert svc.queued == [("webshop_orders.pos_first_fetch", "conn-1")]

  async def test_a_refused_connect_queues_nothing(self, client: httpx.AsyncClient, svc: Services) -> None:
    svc["connect_pos_venue"].answer = {"ok": False, "code": "POS_CONNECT_UNCONFIGURED"}
    response = await client.post("/pos-sales/connections", json={"provider": "heynow", "venue_ref": "v"})
    assert response.status_code == 503
    assert svc.queued == []

  async def test_saves_settings_lists_days_and_connections_and_fetches_on_request(self, client: httpx.AsyncClient, svc: Services) -> None:
    patch = {"settings": {"revenue_accounts": {"0": "2421"}}}
    svc["update_pos_sales_settings"].answer = {"ok": True, "data": {"connection_id": ID, "settings": {}, "reevaluated_days": 2}}
    saved = await client.patch(f"/pos-sales/connections/{ID}/settings", json=patch)
    assert (saved.status_code, saved.json()["data"]["reevaluated_days"]) == (200, 2)
    assert svc["update_pos_sales_settings"].calls[0][2] == {"connection_id": ID, **patch}

    assert (await client.get("/pos-sales/days?status=ready&limit=10")).status_code == 200
    assert svc["list_pos_sales_days"].calls[0][1] == {"status": "ready", "limit": 10}

    assert (await client.get("/pos-sales/connections")).status_code == 200
    assert svc["list_pos_connections"].kwargs[0]["include_ended"] is True

    assert (await client.post("/pos-sales/fetch", json={"business_dates": ["2026-10-01"]})).status_code == 200
    assert svc["fetch_pos_sales_days"].calls[0][2] == {"business_dates": ["2026-10-01"]}

  async def test_limits_fetches_to_six_an_hour_a_company(
    self, client: httpx.AsyncClient, svc: Services, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    asked: list[dict[str, Any]] = []
    real = rate_limit_http.check_rate_limit

    async def check(**kwargs: Any) -> Any:
      asked.append(kwargs)
      return await real(**{**kwargs, "max_requests": 1})

    monkeypatch.setattr(pos_endpoints, "check_rate_limit", check)
    assert [(await client.post("/pos-sales/fetch", json={})).status_code for _ in range(2)] == [200, 429]
    assert asked[0] == {"prefix": "pos_sales:fetch", "identifier": str(company), "max_requests": 6, "window_ms": 3_600_000}
    assert len(svc["fetch_pos_sales_days"].calls) == 1

  async def test_says_connect_is_missing_with_503_rather_than_an_empty_venue_list(self, client: httpx.AsyncClient, svc: Services) -> None:
    svc["list_available_pos_venues"].answer = {"ok": False, "code": "POS_CONNECT_UNCONFIGURED"}
    response = await client.get("/pos-sales/venues")
    assert (response.status_code, response.json()["error"]["code"]) == (503, "POS_CONNECT_UNCONFIGURED")

  async def test_clearing_balance_answers_404_for_a_company_without_a_till(self, client: httpx.AsyncClient, svc: Services) -> None:
    svc["get_pos_clearing_balance"].answer = {"ok": False, "code": "POS_CONNECTION_NOT_FOUND"}
    response = await client.get("/pos-sales/clearing-balance")
    assert (response.status_code, response.json()["error"]["code"]) == (404, "POS_CONNECTION_NOT_FOUND")
    assert svc["get_pos_clearing_balance"].kwargs[0]["as_of"] is None

  async def test_clearing_balance_answers_for_the_active_company_and_the_date_asked(self, client: httpx.AsyncClient, svc: Services, company: UUID) -> None:
    data = {"as_of": "2026-09-30", "accounts": ["1686"], "ledger_balance": 11_500, "fiscal_period_id": "fy", "unbooked_days": 2, "unbooked_amount": 23_001}
    svc["get_pos_clearing_balance"].answer = {"ok": True, "data": data}
    response = await client.get("/pos-sales/clearing-balance?as_of=2026-09-30")
    assert (response.status_code, response.json()["data"]) == (200, data)
    assert svc["get_pos_clearing_balance"].calls == [(str(company),)]
    assert svc["get_pos_clearing_balance"].kwargs[0]["as_of"] == "2026-09-30"


class TestDayReport:
  @pytest.fixture
  def rendered(self, monkeypatch: pytest.MonkeyPatch) -> list[pos_day_report.PosDayReportInput]:
    inputs: list[pos_day_report.PosDayReportInput] = []

    async def render(input_: pos_day_report.PosDayReportInput) -> bytes:
      inputs.append(input_)
      return b"%PDF-1.4 test"

    monkeypatch.setattr(pos_day_report, "render_pos_day_report", render)
    return inputs

  @pytest_asyncio.fixture
  async def connection(self, session: AsyncSession, company: UUID, user: User) -> UUID:
    await upsert_settings(session, company, user.id, company_name="Exempel AB", org_number="556677-8899")
    return await insert_pos_connection(session, company, venue_name="Café Exempel")

  @pytest.mark.usefixtures("company")
  async def test_answers_404_for_a_day_the_company_does_not_have(self, client: httpx.AsyncClient, rendered: list[Any]) -> None:
    for day_id in (uuid4(), "not-a-uuid"):
      response = await client.get(f"/pos-sales/days/{day_id}/report")
      assert (response.status_code, response.json()["error"]["code"]) == (404, "POS_DAY_NOT_FOUND")
    assert rendered == []

  async def test_renders_the_unbooked_day_with_the_proposal_lines_inline(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, connection: UUID, rendered: list[pos_day_report.PosDayReportInput]
  ) -> None:
    day_id = await insert_pos_day(session, company, connection)
    response = await client.get(f"/pos-sales/days/{day_id}/report")
    assert (response.status_code, response.content) == (200, b"%PDF-1.4 test")
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["cache-control"] == "private, no-store"
    disposition = response.headers["content-disposition"]
    assert disposition.startswith("inline;")
    assert "filename*=UTF-8''Dagsrapport_kassa_Caf%C3%A9_Exempel_2026-09-30.pdf" in disposition
    [given] = rendered
    assert [line["account_number"] for line in given.lines or []] == ["1686", "3002", "2621"]
    assert (given.voucher_label, given.company_name, given.org_number) == (None, "Exempel AB", "556677-8899")

  async def test_a_day_without_a_whole_proposal_shows_no_lines(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, connection: UUID, rendered: list[pos_day_report.PosDayReportInput]
  ) -> None:
    model = pos_day(vatGroups=[{"ratePercent": 13, "net": 100, "vat": 12, "gross": 112}])
    day_id = await insert_pos_day(session, company, connection, model)
    assert (await client.get(f"/pos-sales/days/{day_id}/report")).status_code == 200
    assert rendered[0].lines is None

  @pytest.mark.parametrize(("status", "label"), [("posted", "F7"), ("draft", None)])
  async def test_shows_the_booked_vouchers_own_lines_and_its_number(
    self,
    client: httpx.AsyncClient,
    session: AsyncSession,
    company: UUID,
    connection: UUID,
    user: User,
    rendered: list[pos_day_report.PosDayReportInput],
    status: str,
    label: str | None,
  ) -> None:
    period = await insert_period(session, company, user.id)
    for account in ("1930", "3001"):
      await insert_account(session, company, user.id, account)
    lines = (("1930", Decimal(112), 0), ("3001", 0, Decimal(112)))
    entry_id, *_ = await insert_entry(session, company, user.id, period, lines, status=status, voucher_series="F", voucher_number=7)
    day_id = await insert_pos_day(session, company, connection, restaurant_day(), journal_entry_id=entry_id, status="booked", booked_at=datetime.now(UTC))
    assert (await client.get(f"/pos-sales/days/{day_id}/report")).status_code == 200
    assert [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in rendered[0].lines or []] == [
      ("1930", 112, 0),
      ("3001", 0, 112),
    ]
    assert rendered[0].voucher_label == label

  async def test_the_real_renderer_answers_a_pdf(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, connection: UUID) -> None:
    day_id = await insert_pos_day(session, company, connection)
    assert (await client.get(f"/pos-sales/days/{day_id}/report")).content.startswith(b"%PDF")


def run_started(ms_ago: int = 0) -> CronContext:
  return replace(cron_context(), started_at=round(time.time() * 1000) - ms_ago)


class Sync:
  """sync_pos_connection: records what the cron asks and answers what `answer` makes of the connection."""

  def __init__(self) -> None:
    self.answer: Callable[[str], PosSyncResult] = lambda id_: PosSyncResult(id_, "synced")
    self.asked: list[str] = []
    self.deadlines: list[int | None] = []

  async def __call__(self, _session: Any, connection_id: Any, *, log: Any, deadline_ms: int | None = None) -> PosSyncResult:
    self.asked.append(str(connection_id))
    self.deadlines.append(deadline_ms)
    return self.answer(str(connection_id))


class TestPosSalesCron:
  @pytest.fixture
  def sync(self, monkeypatch: pytest.MonkeyPatch) -> Sync:
    double = Sync()
    monkeypatch.setattr(pos_sync, "sync_pos_connection", double)
    monkeypatch.setattr(pos_connect_client, "is_pos_connect_configured", lambda: True)
    return double

  @pytest_asyncio.fixture
  async def due(self, session: AsyncSession, company: UUID) -> tuple[str, str]:
    """Two due connections, beside one that runs later and one that ended."""
    first, second = [
      str(await insert_pos_connection(session, company, next_run_at=datetime(2026, 1, day, tzinfo=UTC), sync_from=date(2026, 1, 1))) for day in (1, 2)
    ]
    await insert_pos_connection(session, company, next_run_at=datetime(2999, 1, 1, tzinfo=UTC))
    await insert_pos_connection(session, company, status="disconnected", ended_at=datetime.now(UTC), next_run_at=datetime(2026, 1, 1, tzinfo=UTC))
    return first, second

  @pytest.mark.usefixtures("due")
  async def test_ends_at_once_on_an_installation_without_a_connector_key(self, session: AsyncSession, sync: Sync, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pos_connect_client, "is_pos_connect_configured", lambda: False)
    assert await jobs.fetch_due_connections(session, cron_context()) == {"success": True, "skipped": True, "reason": "no connector key"}
    assert sync.asked == []

  async def test_fetches_every_active_connection_that_is_due_and_only_those(self, session: AsyncSession, sync: Sync, due: tuple[str, str]) -> None:
    sync.answer = lambda id_: PosSyncResult(id_, "failed" if id_ == due[1] else "synced", fetched=["2026-10-02"])
    ctx = run_started()
    body = await jobs.fetch_due_connections(session, ctx)
    assert sync.asked == list(due)
    assert body == {"success": True, "connections": 2, "fetched": 2, "failed": 1, "deferred": 0, "stoppedEarly": 0, "errors": 0}

  async def test_hands_each_connection_the_run_deadline_and_counts_the_ones_it_stopped(self, session: AsyncSession, sync: Sync, due: tuple[str, str]) -> None:
    sync.answer = lambda id_: PosSyncResult(id_, "synced", stopped_early=id_ == due[1])
    ctx = run_started()
    body = await jobs.fetch_due_connections(session, ctx)
    # 200 s from the start of the run: a day started last (65 s) ends inside the actor's 300 s.
    assert sync.deadlines == [ctx.started_at + 200_000] * 2
    assert (body["stoppedEarly"], body["deferred"]) == (1, 0)

  @pytest.mark.usefixtures("due")
  async def test_starts_no_connection_after_the_deadline(self, session: AsyncSession, sync: Sync) -> None:
    ctx = run_started(ms_ago=200_000)
    body = await jobs.fetch_due_connections(session, ctx)
    assert (sync.asked, body["deferred"], body["errors"]) == ([], 2, 0)

  async def test_keeps_going_when_one_connection_throws(self, session: AsyncSession, sync: Sync, due: tuple[str, str]) -> None:
    def answer(id_: str) -> PosSyncResult:
      if id_ == due[0]:
        raise RuntimeError("boom")
      return PosSyncResult(id_, "synced")

    sync.answer = answer
    ctx = run_started()
    body = await jobs.fetch_due_connections(session, ctx)
    assert (len(sync.asked), body["connections"], body["errors"]) == (2, 2, 1)

  async def test_the_first_fetch_logs_a_failure_and_ends(self, session: AsyncSession, sync: Sync) -> None:
    def answer(_id: str) -> PosSyncResult:
      raise RuntimeError("boom")

    await jobs.run_first_fetch(session, ID)
    sync.answer = answer
    with capture_logs() as logs:
      await jobs.run_first_fetch(session, ID)
    assert sync.asked == [ID, ID]
    assert [(entry["event"], entry["connectionId"]) for entry in logs] == [("first pos fetch after connect failed", ID)]
