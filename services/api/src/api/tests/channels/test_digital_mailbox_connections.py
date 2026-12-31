"""Port of src/lib/digital-mailboxes/__tests__/connections.test.ts, its guarded writes against real rows, and the reads the TS left to
its callers' tests."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.models.user import User
from api.notifications.digital_mailboxes import connections
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

NOW = datetime(2026, 11, 13, 12, tzinfo=UTC).timestamp() * 1000
ADDRESS = {"billo_address": {"line1": "Box 1"}}
ACTIVE = {"receive_state": "active", "account_ref": "account-1", "mailbox_ref": "enrolment-1"}
SENDING = {"send_state": "active", "tenant_ref": "tenant-1"}


def hours_ago(hours: float) -> str:
  return datetime.fromtimestamp(NOW / 1000 - hours * 3600, UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def failing(last_error_at: str | None, **meta: Any) -> connections.Connection:
  return {"last_error": "Billo answered 401" if last_error_at else None, "last_error_at": last_error_at, "provider_meta": {**ADDRESS, **meta}}


class TestFailureBookkeeping:
  def test_starts_the_clock_at_the_first_sweep_that_sees_a_failure_beside_what_provider_meta_holds(self) -> None:
    started = {"providerMeta": {**ADDRESS, "failing_since": hours_ago(0.1)}, "report": False}
    assert connections.failure_bookkeeping(failing(hours_ago(0.1)), NOW) == started

  def test_leaves_a_failure_alone_until_it_is_a_day_old_then_marks_it_reported_once(self) -> None:
    # last_error_at moves on every retry; the start of the failure stays where it was recorded.
    day_old = hours_ago(25)
    assert connections.failure_bookkeeping(failing(hours_ago(0.1), failing_since=hours_ago(23)), NOW) is None
    assert connections.failure_bookkeeping(failing(hours_ago(0.1), failing_since=day_old), NOW) == {
      "providerMeta": {**ADDRESS, "failing_since": day_old, "failure_reported": day_old},
      "report": True,
    }
    assert connections.failure_bookkeeping(failing(hours_ago(0.1), failing_since=day_old, failure_reported=day_old), NOW) is None
    assert connections.CONNECTION_STUCK_AFTER_MS == 24 * 60 * 60_000

  def test_reads_a_start_recorded_as_postgres_wrote_the_timestamp(self) -> None:
    due = connections.failure_bookkeeping(failing(hours_ago(0.1), failing_since="2026-11-12T10:00:00.123456+00:00"), NOW)
    assert due is not None
    assert due["report"] is True

  def test_clears_both_keys_when_the_connection_heals_and_writes_nothing_for_a_healthy_one(self) -> None:
    healed = failing(None, failing_since=hours_ago(30), failure_reported=hours_ago(30))
    assert connections.failure_bookkeeping(healed, NOW) == {"providerMeta": ADDRESS, "report": False}
    assert connections.failure_bookkeeping(failing(None), NOW) is None


@pytest_asyncio.fixture
async def company(session: AsyncSession, user: User) -> UUID:
  return await make_company(session, user)


@pytest_asyncio.fixture
async def row(session: AsyncSession, company: UUID) -> connections.Connection:
  """A row written in an earlier transaction: updated_at moves on the next write (the trigger reads the transaction's now())."""
  connection = await connections.upsert_connection(session, company, "kivra", {"receive_state": "pending", "account_ref": str(uuid4())})
  await session.execute(text("ALTER TABLE digital_mailbox_connections DISABLE TRIGGER digital_mailbox_connections_updated_at"))
  await session.execute(
    text("UPDATE digital_mailbox_connections SET updated_at = '2026-11-13T11:50:00.123456Z' WHERE id = CAST(:id AS uuid)"), {"id": UUID(connection["id"])}
  )
  await session.execute(text("ALTER TABLE digital_mailbox_connections ENABLE TRIGGER digital_mailbox_connections_updated_at"))
  read = await connections.get_connection(session, company, "kivra")
  assert read is not None
  assert read["updated_at"] == "2026-11-13T11:50:00.123456+00:00"
  return read


@pytest.mark.asyncio
class TestGuardedWrites:
  async def test_provider_meta_is_written_only_onto_the_row_as_it_was_read(self, session: AsyncSession, company: UUID, row: connections.Connection) -> None:
    assert await connections.write_provider_meta_if_unchanged(session, row, {"failing_since": "x"}) is True
    written = await connections.get_connection(session, company, "kivra")
    assert written is not None
    assert (written["provider_meta"], written["receive_state"]) == ({"failing_since": "x"}, "pending")

  async def test_answers_false_when_the_row_changed_meanwhile_so_the_run_that_lost_does_not_report(
    self, session: AsyncSession, row: connections.Connection
  ) -> None:
    assert await connections.write_provider_meta_if_unchanged(session, row, {"failing_since": "x"}) is True
    assert await connections.write_provider_meta_if_unchanged(session, row, {}) is False

  async def test_patches_only_the_row_as_it_was_read_and_answers_the_written_row(self, session: AsyncSession, row: connections.Connection) -> None:
    written = await connections.update_connection_if_unchanged(session, row, {**SENDING, "send_activated_at": "2026-11-13T12:00:00.000Z"})
    assert written is not None
    assert (written["id"], written["send_state"], written["send_activated_at"]) == (row["id"], "active", "2026-11-13T12:00:00+00:00")
    assert written["updated_at"] != row["updated_at"]

  async def test_answers_none_when_the_row_changed_meanwhile(self, session: AsyncSession, row: connections.Connection) -> None:
    await connections.update_connection(session, row, {"last_error": "x"})
    assert await connections.update_connection_if_unchanged(session, row, SENDING) is None

  async def test_neither_write_reaches_another_companys_row(self, session: AsyncSession, company: UUID, row: connections.Connection) -> None:
    foreign = {**row, "company_id": str(uuid4())}
    await connections.update_connection(session, foreign, {"last_error": "x"})
    assert await connections.update_connection_if_unchanged(session, foreign, {"last_error": "x"}) is None
    assert await connections.get_connection(session, company, "kivra") == row


@pytest.mark.asyncio
class TestRows:
  async def test_a_company_has_one_row_per_provider_and_an_upsert_changes_only_what_it_names(self, session: AsyncSession, company: UUID, user: User) -> None:
    first = await connections.upsert_connection(session, company, "billo", {**ACTIVE, "receive_connected_by": str(user.id)})
    second = await connections.upsert_connection(session, company, "billo", SENDING)
    assert (second["id"], second["receive_state"], second["receive_connected_by"], second["send_state"]) == (first["id"], "active", str(user.id), "active")
    assert [r["id"] for r in await connections.list_connections(session, company)] == [first["id"]]

  async def test_finds_the_live_row_of_a_provider_account(self, session: AsyncSession, company: UUID, row: connections.Connection) -> None:
    account = {"accountRef": row["account_ref"]}
    found = await connections.find_receiving_connection(session, "kivra", account)
    assert found is not None
    assert found["id"] == row["id"]
    assert await connections.find_receiving_connection(session, "billo", account) is None
    assert await connections.find_receiving_connection(session, "kivra", {**account, "mailboxRef": "other"}) is None
    assert await connections.find_receiving_connection(session, "kivra", {"accountRef": None, "mailboxRef": ""}) is None
    await connections.update_connection(session, row, {"receive_state": "ended"})
    assert await connections.find_receiving_connection(session, "kivra", account) is None

  async def test_lists_the_receiving_rows_the_longest_unread_first(self, session: AsyncSession, user: User) -> None:
    patches = [{"last_synced_at": "2026-11-13T10:00:00Z"}, {"last_synced_at": "2026-11-13T09:00:00Z"}, {}]
    rows = [
      await connections.upsert_connection(session, await make_company(session, user), "kivra", {"receive_state": "active", "account_ref": str(uuid4()), **p})
      for p in patches
    ]
    await connections.upsert_connection(session, UUID(rows[0]["company_id"]), "billo", {"receive_state": "pending"})
    await connections.upsert_connection(session, UUID(rows[1]["company_id"]), "billo", {"receive_state": "ended"})
    assert [r["id"] for r in await connections.list_receiving_connections(session, "kivra")] == [rows[2]["id"], rows[1]["id"], rows[0]["id"]]
    assert len(await connections.list_receiving_connections(session)) == 4

  async def test_lists_the_sender_requests_that_wait_for_the_provider(self, session: AsyncSession, user: User) -> None:
    waiting = {"provider_meta": {"sender_request": {"ref": "r", "status": "pending"}}}
    patches = [waiting, {**waiting, **SENDING}, {"provider_meta": {"sender_request": {"ref": "r", "status": "rejected"}}}, {}]
    rows = [await connections.upsert_connection(session, await make_company(session, user), "kivra", p) for p in patches]
    assert [r["id"] for r in await connections.list_pending_sender_connections(session)] == [rows[0]["id"]]


class TestSenderRequest:
  REQUEST = {"ref": "r1", "status": "pending", "requested_at": "2026-11-13T12:00:00Z", "requested_by": "user-1"}

  def test_is_read_only_while_the_sender_is_not_active(self) -> None:
    connection = {"send_state": "off", "provider_meta": {"sender_request": self.REQUEST}}
    assert connections.sender_request_of(connection) == self.REQUEST
    assert connections.sender_request_of({**connection, "send_state": "active"}) is None
    assert connections.sender_request_of(None) is None

  @pytest.mark.parametrize("request_", [None, "x", [], {"ref": "", "status": "pending"}, {"ref": "r1", "status": "accepted"}, {"status": "pending"}])
  def test_a_malformed_one_is_none(self, request_: Any) -> None:
    assert connections.sender_request_of({"send_state": "off", "provider_meta": {"sender_request": request_}}) is None

  def test_leaves_the_rest_of_provider_meta_when_dropped(self) -> None:
    assert connections.without_sender_request({**ADDRESS, "sender_request": self.REQUEST}) == ADDRESS
    assert connections.without_sender_request(None) == {}


def test_an_error_is_cut_to_the_columns_limit() -> None:
  assert connections.connection_error("x" * 600)["last_error"] == "x" * 500


def test_a_new_mailbox_is_read_thirty_days_back() -> None:
  assert connections.receive_since_from(datetime(2026, 11, 13, 12, tzinfo=UTC)) == "2026-10-14T12:00:00.000Z"
