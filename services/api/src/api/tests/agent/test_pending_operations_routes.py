"""The approval queue and its rejections (agent.api.01): ports of src/app/api/pending-operations/__tests__/route.test.ts,
[id]/reject/__tests__/route.test.ts and bulk-reject/__tests__/route.test.ts, over real rows."""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.agent import repository
from api.agent.pending import reject
from api.reconciliation import db
from api.tests.agent.conftest import pending_operation, scalars, second_company, set_role
from api.tests.fixtures.pg import Line, Seeded, insert_posted_bank_journal_entry, insert_transaction
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/pending-operations"
MISSING = "00000000-0000-4000-8000-000000000000"
NOW = datetime(2026, 11, 29, 10, 0, tzinfo=UTC)


@pytest_asyncio.fixture(autouse=True)
async def _company(tenant: Seeded) -> None: ...


async def booked_row(session: AsyncSession, tenant: Seeded) -> UUID:
  """A bank row of -100 kr with a posted verifikat."""
  row = await insert_transaction(session, tenant.company_id, tenant.user_id)
  lines = (Line("5410", debit_amount=100), Line("1930", credit_amount=100))
  entry = await insert_posted_bank_journal_entry(session, tenant, transaction_id=row, voucher_number=1, lines=lines)
  await session.execute(text("UPDATE transactions SET journal_entry_id = :e WHERE id = :t"), {"e": entry, "t": row})
  return row


async def stored(session: AsyncSession, operation_id: str) -> dict[str, Any]:
  row = await db.one(session, "SELECT * FROM pending_operations WHERE id = CAST(:id AS uuid)", {"id": operation_id})
  assert row is not None
  return row


async def rejections(session: AsyncSession, operation_id: str) -> list[dict[str, Any]]:
  return await db.rows(
    session,
    "SELECT payload, actor FROM processing_history WHERE event_type = 'PendingOperationRejected' AND correlation_id = CAST(:id AS uuid)",
    {"id": operation_id},
  )


async def _database_error(session: AsyncSession, *_: Any, **__: Any) -> None:
  await session.execute(text("SELECT 1 / 0"))


def _fails_on(statement: str, before: Callable[[AsyncSession], Awaitable[None]] | None = None) -> Callable[..., Awaitable[list[dict[str, Any]]]]:
  """`db.rows`, except that the named statement fails; or runs after `before`, as when another session got there first."""

  async def rows(session: AsyncSession, sql: str, params: Any = None) -> list[dict[str, Any]]:
    if sql.strip().startswith(statement):
      if before is None:
        return await db.rows(session, "SELECT 1 / 0")
      await before(session)
    return await db.rows(session, sql, params)

  return rows


class _Db:
  """api.reconciliation.db with another `rows`."""

  def __init__(self, rows: Any) -> None:
    self.rows, self.attempt = rows, db.attempt


@pytest.mark.parametrize(
  ("method", "path"),
  [
    ("GET", URL),
    ("GET", f"{URL}/statuses"),
    ("POST", f"{URL}/{MISSING}/commit"),
    ("POST", f"{URL}/{MISSING}/reject"),
    ("POST", f"{URL}/bulk-commit"),
    ("POST", f"{URL}/bulk-reject"),
  ],
)
async def test_401_when_not_authenticated(anonymous: httpx.AsyncClient, method: str, path: str) -> None:
  assert (await anonymous.request(method, path)).status_code == 401


@pytest.mark.parametrize("path", [f"{MISSING}/commit", f"{MISSING}/reject", "bulk-commit", "bulk-reject"])
async def test_403_for_a_viewer(client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, path: str) -> None:
  await set_role(session, tenant, "viewer")
  response = await client.post(f"{URL}/{path}", json={"ids": [MISSING], "rejection_category": "other"})
  assert (response.status_code, response.json()["error"]["details"]["code"]) == (403, "ROLE_READ_ONLY")


class TestList:
  async def listed(self, client: httpx.AsyncClient, **params: Any) -> dict[str, Any]:
    response = await client.get(URL, params=params)
    assert response.status_code == 200
    return response.json()

  @pytest.mark.parametrize("params", [{"status": "done"}, {"order": "random"}, {"limit": 0}, {"offset": -1}])
  async def test_400_for_an_invalid_query(self, client: httpx.AsyncClient, params: dict[str, Any]) -> None:
    assert (await client.get(URL, params=params)).status_code == 400

  async def test_closes_a_proposal_whose_bank_row_is_already_booked(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    booked = await booked_row(session, tenant)
    waiting = await insert_transaction(session, tenant.company_id, tenant.user_id)
    stale = await pending_operation(session, tenant, None, params={"transaction_id": str(booked), "category": "expense_office"})
    kept = await pending_operation(session, tenant, None, params={"transaction_id": str(waiting), "category": "expense_office"})

    answer = await self.listed(client)

    assert [row["id"] for row in answer["data"]] == [kept]
    assert answer["counts"] == {"pending": 1, "committed": 0, "rejected": 1}
    closed = await stored(session, stale)
    assert (closed["status"], closed["rejection_category"]) == ("rejected", "superseded")
    assert closed["result_data"] == {"auto_rejected": True, "reason": "already_booked"}

  async def test_a_viewer_reads_the_queue_but_closes_nothing(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    booked = await booked_row(session, tenant)
    stale = await pending_operation(session, tenant, None, params={"transaction_id": str(booked)})
    await set_role(session, tenant, "viewer")
    assert [row["id"] for row in (await self.listed(client))["data"]] == [stale]

  async def test_the_history_tabs_close_nothing_and_read_no_locks(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    booked = await booked_row(session, tenant)
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": tenant.fiscal_period_id})
    waiting = await pending_operation(session, tenant, None, params={"transaction_id": str(booked)})
    preview = {"entry_date": "2026-10-05"}
    done = await pending_operation(
      session, tenant, None, operation_type="create_voucher", status="committed", params=preview, preview_data=preview, resolved_at=NOW
    )
    answer = await self.listed(client, status="committed")
    assert [(row["id"], row["preview_data"]) for row in answer["data"]] == [(done, preview)]
    assert (await stored(session, waiting))["status"] == "pending"

  async def test_answers_the_list_and_every_tab_count(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    for status in ("pending", "committed", "committed", "rejected", "failed_partial", "unknown"):
      await pending_operation(session, tenant, None, status=status, resolved_at=None if status == "pending" else NOW)
    other = await second_company(session, tenant)
    await pending_operation(session, tenant, None, company_id=other)

    answer = await self.listed(client)
    assert (len(answer["data"]), answer["count"]) == (1, 1)
    assert answer["counts"] == {"pending": 1, "committed": 2, "rejected": 3}
    assert {row["status"] for row in (await self.listed(client, status="rejected"))["data"]} == {"rejected", "failed_partial", "unknown"}
    partial = await self.listed(client, status="failed_partial")
    assert partial["counts"] == {"failed_partial": 1, "pending": 1, "committed": 2, "rejected": 3}

  async def test_says_which_waiting_proposals_a_period_lock_stops(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    await session.execute(
      text("INSERT INTO company_settings (company_id, user_id, bookkeeping_locked_through) VALUES (:c, :u, DATE '2026-10-31')"),
      {"c": tenant.company_id, "u": tenant.user_id},
    )
    ids = {}
    for date in ("2026-10-05", "2026-11-03"):
      values = {"params": {"entry_date": date}, "preview_data": {"entry_date": date, "total_debit": 1200}}
      ids[date] = await pending_operation(session, tenant, None, operation_type="create_voucher", **values)

    previews = {row["id"]: row["preview_data"] for row in (await self.listed(client))["data"]}

    assert previews[ids["2026-10-05"]] == {
      "entry_date": "2026-10-05",
      "total_debit": 1200,
      "period_status": {"period_id": str(tenant.fiscal_period_id), "status": "locked", "lock_date": "2026-10-31", "date": "2026-10-05"},
    }
    assert "period_status" not in previews[ids["2026-11-03"]]
    # Read only: nothing about the lock is written to the proposal.
    assert "period_status" not in (await stored(session, ids["2026-10-05"]))["preview_data"]

  async def test_the_queue_is_newest_first_unless_asked_otherwise(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    ids = [await pending_operation(session, tenant, None, created_at=NOW + timedelta(hours=h)) for h in range(3)]
    assert [row["id"] for row in (await self.listed(client))["data"]] == ids[::-1]
    assert [row["id"] for row in (await self.listed(client, order="asc"))["data"]] == ids

  async def test_a_decided_tab_is_ordered_by_when_it_was_resolved(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    expired = await pending_operation(session, tenant, None, status="rejected", created_at=NOW - timedelta(days=40), resolved_at=NOW)
    earlier = await pending_operation(session, tenant, None, status="rejected", created_at=NOW - timedelta(days=2), resolved_at=NOW - timedelta(days=1))
    assert [row["id"] for row in (await self.listed(client, status="rejected"))["data"]] == [expired, earlier]

  async def test_pages_over_a_total_order(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    ids = {await pending_operation(session, tenant, None, status="rejected", resolved_at=NOW) for _ in range(5)}
    pages = [(await self.listed(client, status="rejected", limit=2, offset=offset))["data"] for offset in (0, 2, 4)]
    seen = [row["id"] for page in pages for row in page]
    assert seen == sorted(ids, reverse=True)

  async def test_500_when_the_list_cannot_be_read(self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(repository, "list_pending_operations", _database_error)
    response = await client.get(URL)
    assert response.status_code == 500
    assert "division" not in response.json()["error"]


class TestStatuses:
  """Fortknox's own route: Accounted's page read the rows through the browser client."""

  @pytest.mark.parametrize("ids", [None, "", "not-a-uuid", f"{MISSING},", ",".join([MISSING] * 101)])
  async def test_400_without_1_to_100_ids(self, client: httpx.AsyncClient, ids: str | None) -> None:
    assert (await client.get(f"{URL}/statuses", params={} if ids is None else {"ids": ids})).status_code == 400

  async def test_answers_the_status_of_the_companys_own(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    waiting = await pending_operation(session, tenant, None)
    done = await pending_operation(session, tenant, None, status="committed")
    foreign = await pending_operation(session, tenant, None, company_id=await second_company(session, tenant))
    response = await client.get(f"{URL}/statuses", params={"ids": f"{waiting},{done},{foreign},{MISSING}"})
    assert response.status_code == 200
    assert {row["id"]: row["status"] for row in response.json()["data"]} == {str(waiting): "pending", str(done): "committed"}


class TestReject:
  async def reject(self, client: httpx.AsyncClient, operation_id: str, **body: Any) -> httpx.Response:
    return await client.post(f"{URL}/{operation_id}/reject", json={"rejection_category": "wrong_amount", **body})

  async def test_404_for_a_missing_malformed_or_foreign_operation(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    foreign = await pending_operation(session, tenant, None, company_id=await second_company(session, tenant))
    for operation_id in (MISSING, "op-1", foreign):
      response = await self.reject(client, operation_id)
      assert (response.status_code, response.json()) == (404, {"error": "Pending operation not found"})
    assert (await stored(session, foreign))["status"] == "pending"

  async def test_500_when_the_operation_cannot_be_read(self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reject, "db", _Db(_fails_on("SELECT id, status")))
    response = await self.reject(client, MISSING)
    assert (response.status_code, response.json()) == (500, {"error": "Åtgärden kunde inte avvisas. Försök igen."})

  @pytest.mark.parametrize(
    ("status", "says"),
    [
      ("committed", "Operation already committed: it was approved explicitly"),
      ("rejected", "Operation already rejected."),
      ("failed_partial", "see result_data.posted_ids"),
      ("unknown", "Check the ledger"),
    ],
  )
  async def test_409_when_already_resolved(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, status: str, says: str) -> None:
    operation_id = await pending_operation(session, tenant, None, status=status, resolved_at=NOW)
    response = await self.reject(client, operation_id)
    assert (response.status_code, response.json()["status"]) == (409, status)
    assert says in response.json()["error"]

  async def test_rejects_and_records_who_and_why(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    operation_id = await pending_operation(session, tenant, None, risk_level="medium")
    response = await self.reject(client, operation_id, rejection_reason="  Fel belopp  ")
    assert (response.status_code, response.json()) == (200, {"data": {"id": operation_id, "status": "rejected"}})
    row = await stored(session, operation_id)
    assert (row["status"], row["rejection_category"], row["rejection_reason"]) == ("rejected", "wrong_amount", "Fel belopp")
    assert row["resolved_at"] is not None
    assert row["result_data"] == {"rejected_by": str(tenant.user_id), "rejected_via": "user", "reason": "Fel belopp"}
    (event,) = await rejections(session, operation_id)
    assert event["payload"] == {
      "operation_id": operation_id,
      "operation_type": "categorize_transaction",
      "risk_level": "medium",
      "channel": "app",
      "has_reason": True,
    }
    assert event["actor"] == {"type": "user", "id": str(tenant.user_id)}

  @pytest.mark.parametrize("body", [{"rejection_category": None}, {"rejection_category": "expired"}, {"rejection_reason": "x" * 2001}])
  async def test_400_without_a_category_a_client_may_give(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, body: dict[str, Any]) -> None:
    operation_id = await pending_operation(session, tenant, None)
    assert (await self.reject(client, operation_id, **body)).status_code == 400
    assert (await client.post(f"{URL}/{operation_id}/reject", json={})).status_code == 400
    assert (await stored(session, operation_id))["status"] == "pending"

  async def test_takes_superseded_from_the_assistant(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    operation_id = await pending_operation(session, tenant, None)
    assert (await self.reject(client, operation_id, rejection_category="superseded")).status_code == 200
    assert (await stored(session, operation_id))["rejection_category"] == "superseded"

  async def test_409_when_an_approval_claims_the_row_between_the_read_and_the_write(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    operation_id = await pending_operation(session, tenant, None)

    async def claim(other: AsyncSession) -> None:
      await other.execute(text("UPDATE pending_operations SET status = 'committing'"))

    monkeypatch.setattr(reject, "db", _Db(_fails_on("UPDATE pending_operations", claim)))
    response = await self.reject(client, operation_id)
    assert response.status_code == 409
    assert "hann behandlas av någon annan" in response.json()["error"]
    assert (await stored(session, operation_id))["status"] == "committing"


class TestBulkReject:
  async def reject(self, client: httpx.AsyncClient, ids: list[str], **body: Any) -> httpx.Response:
    return await client.post(f"{URL}/bulk-reject", json={"ids": ids, "rejection_category": "duplicate", **body})

  @pytest.mark.parametrize(
    "body",
    [{"ids": []}, {"ids": ["op-1"]}, {"rejection_category": None}, {"rejection_category": "superseded"}, {"rejection_category": "wrong"}],
  )
  async def test_400_for_an_invalid_body(self, client: httpx.AsyncClient, body: dict[str, Any]) -> None:
    assert (await self.reject(client, body.pop("ids", [MISSING]), **body)).status_code == 400

  async def test_500_when_the_operations_cannot_be_read(self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reject, "db", _Db(_fails_on("SELECT id, status")))
    response = await self.reject(client, [MISSING])
    assert (response.status_code, response.json()) == (500, {"error": "Åtgärderna kunde inte hämtas. Försök igen."})

  async def test_500_when_the_update_fails(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    operation_id = await pending_operation(session, tenant, None)
    monkeypatch.setattr(reject, "db", _Db(_fails_on("UPDATE pending_operations")))
    response = await self.reject(client, [operation_id])
    assert (response.status_code, response.json()) == (500, {"error": "Operationerna kunde inte avvisas. Försök igen."})

  async def test_answers_each_and_sums_them(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    waiting = [await pending_operation(session, tenant, None, risk_level=risk) for risk in ("low", "high")]
    committed = await pending_operation(session, tenant, None, status="committed", resolved_at=NOW)
    unclear = await pending_operation(session, tenant, None, status="unknown", resolved_at=NOW)
    response = await self.reject(client, [waiting[0], committed, MISSING, unclear, waiting[1]], rejection_reason=" Dubblett ")
    assert response.status_code == 200
    assert response.json()["data"] == {
      "results": [
        {"id": waiting[0], "status": "rejected"},
        {"id": committed, "status": "skipped", "error": "Redan hanterad (godkänd)"},
        {"id": MISSING, "status": "failed", "error": "Åtgärden kunde inte hittas."},
        {"id": unclear, "status": "skipped", "error": "Redan hanterad (utfall oklart)"},
        {"id": waiting[1], "status": "rejected"},
      ],
      "summary": {"total": 5, "rejected": 2, "skipped": 2, "failed": 1},
    }
    for operation_id in waiting:
      row = await stored(session, operation_id)
      assert (row["status"], row["rejection_category"], row["rejection_reason"]) == ("rejected", "duplicate", "Dubblett")
      assert len(await rejections(session, operation_id)) == 1
    assert (await stored(session, committed))["status"] == "committed"

  async def test_a_row_resolved_between_the_read_and_the_write_is_skipped(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    operation_id = await pending_operation(session, tenant, None)

    async def claim(other: AsyncSession) -> None:
      await other.execute(text("UPDATE pending_operations SET status = 'committing'"))

    monkeypatch.setattr(reject, "db", _Db(_fails_on("UPDATE pending_operations", claim)))
    response = await self.reject(client, [operation_id])
    assert response.json()["data"]["results"] == [{"id": operation_id, "status": "skipped", "error": "Hanterades i en annan session."}]
    assert await scalars(session, "SELECT count(*) FROM processing_history WHERE correlation_id = CAST(:id AS uuid)", id=operation_id) == [0]


async def test_an_unknown_id_in_a_whole_batch_writes_nothing(client: httpx.AsyncClient) -> None:
  ids = [str(uuid4()) for _ in range(3)]
  response = await client.post(f"{URL}/bulk-reject", json={"ids": ids, "rejection_category": "other"})
  assert response.json()["data"]["summary"] == {"total": 3, "rejected": 0, "skipped": 0, "failed": 3}
