"""Port of src/extensions/general/enable-banking/__tests__/sync-rate-limited.test.ts (13 cases): POST /sync when the bank
rate-limits the consent, and the person asking for the sync.

As in the TS, syncAccountTransactions is replaced (the accounts-route Harness) and persist_bank_sync_result is a
recorder. The TS's service-role client recorded the cooldown hold (`sync_lease_until` on every connection of the
session); here hold_sync_lease runs for real and the hold is read off the rows, told from the ordinary 15-minute hold
the route always makes by its length (rate_limit_hold_until, the rule the route itself reads). updateSpy's other
writes are the row's status, error_message and last_synced_at, and the persist recorder.
"""

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from api.mcp import service as connect
from api.models.user import User
from api.open_banking import sync_lease as lease
from api.open_banking.api_client import REAUTH_REQUIRED_MESSAGE, AspspUnavailableError, SessionExpiredError
from api.open_banking.sync_lease import DAILY_QUOTA_COOLDOWN_MS, SYNC_COOLDOWN_MS
from api.tests.banking.enable_banking_harness import Gates, body_of, make_ctx, make_request, route
from api.tests.banking.enable_banking_harness import gates as gates
from api.tests.banking.test_enable_banking_accounts_route import Harness, sync_result
from api.tests.ledger.owner_fakes import fake_if_stubbed
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SYNC = route("POST", "/sync")

SVEA_BODY = '{"code":429,"message":"limit for SE4550000000058398257466","error":"ASPSP_RATE_LIMIT_EXCEEDED"}'


def svea_limit() -> AspspUnavailableError:
  return AspspUnavailableError(429, SVEA_BODY, "rate-limited", "2026-05-23", {"dailyQuota": True})


def now_ms() -> float:
  return datetime.now(UTC).timestamp() * 1000


def iso(ms: float) -> str:
  return datetime.fromtimestamp(ms / 1000, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@pytest.fixture
def h(monkeypatch: pytest.MonkeyPatch, gates: Gates, session: AsyncSession, company: UUID, user: User) -> Harness:
  # The failure event names the transport (direct or connector): mcp's bankConnectorMode, direct while it is a stub.
  fake_if_stubbed(monkeypatch, connect, "bank_connector_mode", lambda company_id=None: None)
  return Harness(monkeypatch, session, company, user)


async def connection(h: Harness, label: str = "conn-1", **overrides: Any) -> str:
  values: dict[str, Any] = {
    "bank_name": "Svea Bank",
    "session_id": "sess-shared",
    "last_synced_at": datetime(2026, 9, 19, 5, tzinfo=UTC),
    "sync_lease_until": datetime(1970, 1, 1, tzinfo=UTC),
    **overrides,
  }
  return await h.connection(label, status="active", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}], **values)


PERSON_HEADERS = {"x-forwarded-for": "203.0.113.7, 10.0.0.1", "user-agent": "Mozilla/5.0 test"}


async def sync(h: Harness, connection_id: str, headers: dict[str, str] | None = None) -> Any:
  ctx, h.log, h.emit = make_ctx(h.session, h.company, h.user.id)
  return await SYNC(make_request("POST", "/sync", {"connection_id": connection_id}, headers=headers), ctx)


async def row(h: Harness, connection_id: str) -> dict[str, Any]:
  found = await h.session.execute(
    text("SELECT status, error_message, last_synced_at, sync_lease_until, session_id FROM bank_connections WHERE id = :id"), {"id": connection_id}
  )
  return dict(found.mappings().one())


def held_for_3h() -> datetime:
  return datetime.now(UTC) + timedelta(hours=3)


def cooldown_of(r: dict[str, Any]) -> float | None:
  """The rate-limit cooldown a row holds (a lease longer than one ordinary window), as the route reads it."""
  return lease.rate_limit_hold_until(r, now_ms())


class TestSyncBankRateLimit:
  async def test_answers_sveas_429_as_429_bank_rate_limited_not_500_or_503(self, h: Harness) -> None:
    h.sync_error = svea_limit()
    connection_id = await connection(h)
    before = now_ms()
    res = await sync(h, connection_id)
    body = body_of(res)
    assert res.status_code == 429
    assert {k: body[k] for k in ("code", "retryable", "connection_id")} == {"code": "BANK_RATE_LIMITED", "retryable": True, "connection_id": connection_id}
    # Both languages, worded as "at the earliest", never as the bank's reset.
    assert body["error"].startswith("Banken begränsar just nu ")
    assert " Försök igen tidigast " in body["error"]
    assert "Anslutningen behöver inte förnyas." in body["error"]
    assert "at the earliest" in body["error_en"]
    next_allowed = datetime.fromisoformat(body["next_allowed_at"].replace("Z", "+00:00")).timestamp() * 1000
    assert next_allowed >= before + DAILY_QUOTA_COOLDOWN_MS - 1
    assert body["retry_after_seconds"] == DAILY_QUOTA_COOLDOWN_MS / 1000
    assert res.headers["Retry-After"] == str(body["retry_after_seconds"])

  async def test_keeps_the_connection_as_it_is(self, h: Harness) -> None:
    h.sync_error = svea_limit()
    connection_id = await connection(h)
    before = await row(h, connection_id)
    await sync(h, connection_id)
    after = await row(h, connection_id)
    # No status flip, no error_message, no last_synced_at: only the lease moved.
    assert {k: after[k] for k in ("status", "error_message", "last_synced_at")} == {k: before[k] for k in ("status", "error_message", "last_synced_at")}
    assert h.persist_calls == []

  async def test_holds_the_cooldown_on_every_connection_of_the_shared_consent(self, h: Harness) -> None:
    h.sync_error = svea_limit()
    connection_id = await connection(h)
    sibling = await connection(h, "conn-2", bank_name="Svea Bank (syskon)")
    other_session = await connection(h, "conn-3", session_id="sess-other")
    res = await sync(h, connection_id)
    held = body_of(res)["next_allowed_at"]
    for cid in (connection_id, sibling):
      assert iso((await row(h, cid))["sync_lease_until"].timestamp() * 1000) == held
    assert cooldown_of(await row(h, other_session)) is None

  async def test_records_a_rate_limited_failure_event_with_the_provider_code_and_timing_never_the_body(self, h: Harness) -> None:
    h.sync_error = svea_limit()
    connection_id = await connection(h)
    await sync(h, connection_id)
    events = h.emit.wire()
    assert len(events) == 1
    event = events[0]
    assert event["type"] == "bank_connection.sync_failed"
    payload = event["payload"]
    assert {k: payload[k] for k in ("errorClass", "trigger", "status", "httpStatus", "ebCode", "cooldownSeconds")} == {
      "errorClass": "rate_limited",
      "trigger": "manual",
      "status": "active",
      "httpStatus": 429,
      "ebCode": "ASPSP_RATE_LIMIT_EXCEEDED",
      "cooldownSeconds": DAILY_QUOTA_COOLDOWN_MS / 1000,
    }
    assert "SE45" not in json.dumps(event, default=str)
    assert "SE45" not in json.dumps(h.log.calls["warn"], default=str)

  async def test_is_blocked_by_a_held_cooldown_without_calling_the_bank(self, h: Harness) -> None:
    until = now_ms() + 3 * 60 * 60_000
    connection_id = await connection(h, sync_lease_until=datetime.fromtimestamp(until / 1000, UTC))
    before = await row(h, connection_id)
    res = await sync(h, connection_id)
    body = body_of(res)
    assert res.status_code == 429
    assert body["code"] == "BANK_RATE_LIMITED"
    assert body["next_allowed_at"] == iso(until)
    assert h.sync_calls == []
    assert await row(h, connection_id) == before
    assert h.persist_calls == []
    assert h.emit.events == []

  async def test_is_never_blocked_by_the_ordinary_15_minute_lease_of_a_recent_cron_or_agent_sync(self, h: Harness) -> None:
    h.sync_result = sync_result(imported=1)
    connection_id = await connection(h, sync_lease_until=datetime.now(UTC) + timedelta(milliseconds=SYNC_COOLDOWN_MS - 1000))
    res = await sync(h, connection_id)
    assert res.status_code == 200
    assert len(h.sync_calls) == 1

  async def test_syncs_normally_once_the_cooldown_has_expired(self, h: Harness) -> None:
    h.sync_result = sync_result(imported=3)
    connection_id = await connection(h, sync_lease_until=datetime.now(UTC) - timedelta(seconds=1))
    res = await sync(h, connection_id)
    assert res.status_code == 200
    assert len(h.sync_calls) == 1
    assert isinstance(h.persist_calls[0]["p_completed_at"], str)

  async def test_an_expired_session_still_follows_the_reconnect_flow(self, h: Harness) -> None:
    h.sync_error = SessionExpiredError(401, "SESSION_EXPIRED")
    connection_id = await connection(h)
    res = await sync(h, connection_id)
    body = body_of(res)
    assert res.status_code == 409
    assert body["code"] == "SESSION_EXPIRED"
    assert body["reauth_required"] is True
    after = await row(h, connection_id)
    assert (after["status"], after["error_message"], after["session_id"]) == ("expired", REAUTH_REQUIRED_MESSAGE, "sess-shared")
    assert cooldown_of(after) is None

  async def test_a_bank_that_is_merely_unavailable_still_answers_503_bank_unavailable(self, h: Harness) -> None:
    h.sync_error = AspspUnavailableError(400, '{"error":"ASPSP_ERROR"}', "ladder-exhausted", "2026-08-01")
    connection_id = await connection(h)
    res = await sync(h, connection_id)
    assert res.status_code == 503
    assert body_of(res)["code"] == "BANK_UNAVAILABLE"
    assert cooldown_of(await row(h, connection_id)) is None


class TestSyncThePersonAsking:
  async def test_sends_the_person_to_the_bank_so_the_read_does_not_spend_the_background_budget(self, h: Harness) -> None:
    h.sync_result = sync_result(imported=1)
    res = await sync(h, await connection(h), PERSON_HEADERS)
    assert res.status_code == 200
    signer = h.sync_calls[0][8]["signer"]
    assert (signer["ipAddress"], signer["userAgent"]) == ("203.0.113.7", "Mozilla/5.0 test")

  async def test_lets_a_person_through_a_held_background_cooldown(self, h: Harness) -> None:
    h.sync_result = sync_result(imported=1)
    res = await sync(h, await connection(h, sync_lease_until=held_for_3h()), PERSON_HEADERS)
    assert res.status_code == 200
    assert len(h.sync_calls) == 1

  async def test_answers_and_holds_as_before_when_the_bank_refuses_the_person_too(self, h: Harness) -> None:
    h.sync_error = svea_limit()
    connection_id = await connection(h, sync_lease_until=held_for_3h())
    res = await sync(h, connection_id, PERSON_HEADERS)
    assert res.status_code == 429
    # The hold is the bank's new one, not the three hours it replaced.
    assert iso((await row(h, connection_id))["sync_lease_until"].timestamp() * 1000) == body_of(res)["next_allowed_at"]
    assert (cooldown_of(await row(h, connection_id)) or 0) > now_ms() + DAILY_QUOTA_COOLDOWN_MS - 60_000

  async def test_keeps_the_held_cooldown_through_the_hosted_connector_which_cannot_carry_the_person(self, h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connect, "bank_connector_mode", lambda company_id=None: {"baseUrl": "https://connect.test/api/connect/bank", "key": "k"})
    res = await sync(h, await connection(h, sync_lease_until=held_for_3h()), PERSON_HEADERS)
    assert res.status_code == 429
    assert h.sync_calls == []
