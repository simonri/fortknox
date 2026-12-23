"""Port of src/extensions/general/enable-banking/lib/__tests__/trigger-sync.test.ts (34 cases, 35 rows):
triggerConnectionSync, the agent-triggered sync (api.open_banking.trigger_sync, ported early by banking.api.03).

As in the TS, syncAccountTransactions and the event bus are replaced. The rest is real: the connection and membership
rows, the durable lease (the conditional claim the TS's client double reproduced is the real UPDATE), the SIE overlap
read, persist_bank_sync_result (spied, and answered by a case that needs a refusal or a database error) and
persist_bank_sync_failure. Where the TS asserted on the recorded update payloads, the port reads the row back.
"""

import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.cash_accounts.manage import CashAccountRpcError
from api.mcp import service as connect
from api.models.user import User
from api.open_banking import run_connection_sync, sync, trigger_sync
from api.open_banking.api_client import (
  REAUTH_REQUIRED_MESSAGE,
  SYNC_FAILED_MESSAGE,
  AspspUnavailableError,
  ConnectorSyncError,
  ProviderCredentialError,
  SessionExpiredError,
)
from api.open_banking.sync_lease import DAILY_QUOTA_COOLDOWN_MS, SYNC_COOLDOWN_MS, iso_ms
from api.open_banking.trigger_sync import trigger_connection_sync
from api.settings import settings
from api.tests.banking.conftest import insert_transaction, set_role
from api.tests.banking.enable_banking_harness import RecordingLog
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.transactions import bank_sync
from api.transactions.bank_sync import BANK_ROUTE_NEEDS_CONFIGURATION_MESSAGE
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 9, 2, 9, 0, tzinfo=UTC).timestamp() * 1000
DAY_MS = 24 * 60 * 60 * 1000
EPOCH = "1970-01-01T00:00:00.000Z"


def _ms(value: Any) -> float | None:
  return value.timestamp() * 1000 if value is not None else None


class Bus:
  """`eventBus.emit: vi.fn()`: records each event; raises `error` when set."""

  def __init__(self) -> None:
    self.events: list[Any] = []
    self.error: Exception | None = None

  async def emit(self, ev: Any, *, session: Any) -> None:
    self.events.append(ev)
    if self.error is not None:
      raise self.error

  def of(self, event_type: str) -> list[dict[str, Any]]:
    return [e.payload.to_wire() for e in self.events if e.type == event_type]


class Harness:
  def __init__(self, monkeypatch: pytest.MonkeyPatch, session: AsyncSession, company: UUID, user: User) -> None:
    self.session = session
    self.company = str(company)
    self.user = str(user.id)
    self.connection_id = str(uuid4())
    self.log = RecordingLog()
    self.bus = Bus()
    self.sync_calls: list[tuple[Any, ...]] = []
    self.sync_result: dict[str, Any] = {"imported": 2, "duplicates": 5, "errors": 0}
    self.sync_error: Exception | None = None
    self.inserted: list[str] = []
    self.rpc_calls: list[dict[str, Any]] = []
    self.rpc_answer: Any = None
    real_rpc = bank_sync.persist_bank_sync_result_rpc

    async def sync_account_transactions(session: AsyncSession, company_id: str, user_id: str, connection_id: str, *rest: Any) -> Any:
      self.sync_calls.append((company_id, user_id, connection_id, *rest))
      if self.sync_error is not None:
        raise self.sync_error
      if self.sync_result["imported"] > 0:
        inserted = await insert_transaction(session, UUID(company_id), UUID(user_id), bank_connection_id=UUID(connection_id))
        self.inserted.append(str(inserted))
        return {**self.sync_result, "transactionIds": [str(inserted)]}
      return self.sync_result

    async def persist_rpc(
      session: AsyncSession, company_id: Any, connection_id: Any, session_id: Any, started: Any, completed: Any, accounts: Any, initial: Any
    ) -> Any:
      self.rpc_calls.append({"p_company_id": str(company_id), "p_completed_at": completed, "p_accounts": accounts})
      if isinstance(self.rpc_answer, Exception):
        raise self.rpc_answer
      if self.rpc_answer is not None:
        return self.rpc_answer
      return await real_rpc(session, company_id, connection_id, session_id, started, completed, accounts, initial)

    monkeypatch.setattr(sync, "sync_account_transactions", sync_account_transactions)
    monkeypatch.setattr(bank_sync, "persist_bank_sync_result_rpc", persist_rpc)
    monkeypatch.setattr(trigger_sync, "event_bus", self.bus)
    monkeypatch.setattr(run_connection_sync, "event_bus", self.bus)
    # The connector mode (api.mcp, not landed): the direct Enable Banking provider, as the TS's unset env.
    fake_if_stubbed(monkeypatch, connect, "bank_connector_mode", lambda company_id=None: None)

  async def connection(self, **overrides: Any) -> None:
    values: dict[str, Any] = {
      "id": self.connection_id,
      "user_id": self.user,
      "company_id": self.company,
      "bank_name": "Swedbank",
      "status": "active",
      "session_id": "session-1",
      "accounts_data": [
        {"uid": "acc-1", "currency": "SEK", "enabled": True, "balance": 100},
        {"uid": "acc-2", "currency": "SEK", "enabled": False, "balance": 5},
      ],
      "last_synced_at": iso_ms(NOW - 2 * DAY_MS),
      "error_message": None,
      "sync_lease_until": EPOCH,
      **overrides,
    }
    values["accounts_data"] = json.dumps(values["accounts_data"])
    await self.session.execute(text("DELETE FROM bank_connections WHERE id = :id"), {"id": self.connection_id})
    binds = ", ".join(
      "CAST(:accounts_data AS jsonb)"
      if k == "accounts_data"
      else f"CAST(CAST(:{k} AS text) AS timestamptz)"
      if k in ("last_synced_at", "sync_lease_until")
      else f":{k}"
      for k in values
    )
    await self.session.execute(text(f"INSERT INTO bank_connections ({', '.join(values)}) VALUES ({binds})"), values)

  async def row(self) -> dict[str, Any]:
    row = (
      (
        await self.session.execute(
          text("SELECT status, error_message, last_synced_at, sync_lease_until, accounts_data FROM bank_connections WHERE id = :id"), {"id": self.connection_id}
        )
      )
      .mappings()
      .one()
    )
    return dict(row)

  async def run(self, now: float = NOW, connection_id: str | None = None) -> dict[str, Any]:
    return await trigger_connection_sync(
      self.session, {"companyId": self.company, "userId": self.user, "connectionId": connection_id or self.connection_id, "log": self.log, "now": now}
    )


@pytest_asyncio.fixture
async def h(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, company: UUID, user: User) -> Harness:
  harness = Harness(monkeypatch, session, company, user)
  await harness.connection()
  return harness


def matches(result: dict[str, Any], expected: dict[str, Any]) -> bool:
  """`toMatchObject`."""
  return all(result.get(k) == v for k, v in expected.items())


class TestTriggerConnectionSync:
  @pytest.mark.parametrize("status", ["active", "error"])
  async def test_leaves_connection_state_and_cursor_intact_on_a_routing_conflict(self, status: str, h: Harness) -> None:
    await h.connection(status=status, error_message="existing message")
    before = await h.row()
    h.sync_error = CashAccountRpcError("BANK_CONFIGURATION_CHANGED", "PT409")
    assert matches(await h.run(), {"ok": False, "code": "BANK_SYNC_FAILED", "status": status})
    assert h.rpc_calls == []
    after = await h.row()
    assert (after["status"], after["error_message"], after["last_synced_at"], after["accounts_data"]) == (
      before["status"],
      before["error_message"],
      before["last_synced_at"],
      before["accounts_data"],
    )

  async def test_stores_the_account_selection_advice_on_an_unresolved_route_keeping_status_and_cursor(self, h: Harness) -> None:
    before = await h.row()
    h.sync_error = CashAccountRpcError("BANK_INGEST_ROUTE_UNRESOLVED", "PT409")
    assert matches(await h.run(), {"ok": False, "code": "BANK_SYNC_FAILED", "status": "active"})
    assert h.rpc_calls == []
    after = await h.row()
    assert after["error_message"] == BANK_ROUTE_NEEDS_CONFIGURATION_MESSAGE
    assert (after["status"], after["last_synced_at"]) == ("active", before["last_synced_at"])

  async def test_syncs_only_the_enabled_accounts_over_the_gap_aware_window_and_stamps_last_synced_at(self, h: Harness) -> None:
    result = await h.run()
    assert result["ok"] is True
    assert matches(result, {"connection_id": h.connection_id, "bank": "Swedbank", "imported": 2, "duplicates": 5})
    # Synced 2 days ago: the 7-day floor applies.
    assert result["from_date"] == iso_ms(NOW - 7 * DAY_MS).split("T")[0]
    assert result["to_date"] == "2026-09-02"
    assert len(h.sync_calls) == 1
    assert h.sync_calls[0][3]["uid"] == "acc-1"
    assert h.rpc_calls == [{"p_company_id": h.company, "p_completed_at": result["last_synced_at"], "p_accounts": [{"uid": "acc-1", "balance": 100}]}]
    row = await h.row()
    assert _ms(row["last_synced_at"]) == datetime.fromisoformat(result["last_synced_at"]).timestamp() * 1000
    assert [a["uid"] for a in row["accounts_data"]] == ["acc-1", "acc-2"]

  async def test_announces_the_inserted_rows_exactly_once_through_the_runner(self, h: Harness) -> None:
    assert (await h.run())["ok"] is True
    events = h.bus.of("transaction.synced")
    assert len(events) == 1
    assert [t["id"] for t in events[0]["transactions"]] == h.inserted
    assert len(h.inserted) == 1
    assert (events[0]["userId"], events[0]["companyId"]) == (h.user, h.company)

  async def test_announces_nothing_when_the_sync_inserted_no_row(self, h: Harness) -> None:
    h.sync_result = {"imported": 0, "duplicates": 7, "errors": 0, "transactionIds": []}
    assert (await h.run())["ok"] is True
    assert h.bus.of("transaction.synced") == []

  async def test_announces_nothing_for_a_viewer_whose_sync_stores_the_rows_raw(self, h: Harness) -> None:
    await set_role(h.session, UUID(h.company), UUID(h.user), "viewer")
    assert (await h.run())["ok"] is True
    assert len(h.inserted) == 1
    assert h.bus.of("transaction.synced") == []

  async def test_widens_the_window_to_cover_a_longer_gap_and_asks_for_the_deepest_history_past_a_month(self, h: Harness) -> None:
    await h.connection(last_synced_at=iso_ms(NOW - 40 * DAY_MS))
    result = await h.run()
    assert result["ok"] is True
    assert result["from_date"] == iso_ms(NOW - 41 * DAY_MS).split("T")[0]
    assert h.sync_calls[0][7]["strategy"] == "longest"

  async def test_does_not_report_success_or_write_a_cursor_when_persistence_rejects_the_fetched_snapshot(self, h: Harness) -> None:
    before = await h.row()
    h.rpc_answer = {"applied": False, "reason": "session_changed"}
    assert matches(await h.run(), {"ok": False, "code": "BANK_SYNC_FAILED"})
    after = await h.row()
    assert (after["last_synced_at"], after["accounts_data"]) == (before["last_synced_at"], before["accounts_data"])
    assert h.bus.of("transaction.synced") == []

  async def test_surfaces_a_database_persistence_error_after_bank_rows_have_been_fetched(self, h: Harness) -> None:
    before = await h.row()
    h.rpc_answer = CashAccountRpcError("timeout", "57014")
    assert matches(await h.run(), {"ok": False, "code": "BANK_SYNC_FAILED"})
    assert (await h.row())["last_synced_at"] == before["last_synced_at"]

  async def test_refuses_with_a_cooldown_when_the_connection_synced_within_15_minutes(self, h: Harness) -> None:
    synced_at = NOW - 5 * 60 * 1000
    await h.connection(last_synced_at=iso_ms(synced_at))
    result = await h.run()
    assert matches(result, {"ok": False, "code": "BANK_SYNC_COOLDOWN", "next_allowed_at": iso_ms(synced_at + SYNC_COOLDOWN_MS), "retry_after_seconds": 600})
    assert h.sync_calls == []

  async def test_claims_the_durable_lease_before_calling_the_bank(self, h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    leases_seen: list[Any] = []
    inner = sync.sync_account_transactions

    async def recording(session: AsyncSession, *args: Any) -> Any:
      leases_seen.append((await h.row())["sync_lease_until"])
      return await inner(session, *args)

    monkeypatch.setattr(sync, "sync_account_transactions", recording)
    await h.run()
    assert _ms((await h.row())["sync_lease_until"]) == NOW + SYNC_COOLDOWN_MS
    # The claim is written before syncAccountTransactions runs.
    assert [_ms(v) for v in leases_seen] == [NOW + SYNC_COOLDOWN_MS]

  async def test_throttles_a_failing_connection_by_the_lease_not_only_by_last_synced_at(self, h: Harness) -> None:
    h.sync_error = RuntimeError("ASPSP 500")
    first = await h.run()
    assert matches(first, {"ok": False, "code": "BANK_SYNC_FAILED"})
    # A second instance re-reads the row: the lease is now held.
    second = await h.run(NOW + 60 * 1000)
    assert matches(second, {"ok": False, "code": "BANK_SYNC_COOLDOWN", "next_allowed_at": iso_ms(NOW + SYNC_COOLDOWN_MS), "retry_after_seconds": 14 * 60})
    assert len(h.sync_calls) == 1

  async def test_loses_the_race_to_a_concurrent_claimer_and_never_calls_the_bank(self, h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    # Our read saw no lease; between the read and the claim another instance took it. The conditional UPDATE matches
    # no row.
    real_claim = trigger_sync.lease.claim_sync_lease

    async def concurrent_claim(session: AsyncSession, connection_id: str, now: float, *rest: Any) -> bool:
      await session.execute(
        text("UPDATE bank_connections SET sync_lease_until = CAST(CAST(:u AS text) AS timestamptz) WHERE id = :id"),
        {"u": iso_ms(NOW + SYNC_COOLDOWN_MS - 1000), "id": connection_id},
      )
      return await real_claim(session, connection_id, now, *rest)

    monkeypatch.setattr(trigger_sync.lease, "claim_sync_lease", concurrent_claim)
    result = await h.run()
    assert matches(result, {"ok": False, "code": "BANK_SYNC_COOLDOWN"})
    assert h.sync_calls == []
    assert h.rpc_calls == []

  async def test_accepts_a_sync_once_a_previous_lease_has_expired(self, h: Harness) -> None:
    await h.connection(sync_lease_until=iso_ms(NOW - 1000))
    result = await h.run()
    assert result["ok"] is True
    assert _ms((await h.row())["sync_lease_until"]) == NOW + SYNC_COOLDOWN_MS

  async def test_refuses_with_enable_banking_sunset_once_the_feed_has_ended(self, h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "OPENPAYMENTS_SWITCH_DEADLINE", "2026-01-01")
    before = await h.row()
    assert await h.run() == {"ok": False, "code": "ENABLE_BANKING_SUNSET", "connection_id": h.connection_id, "status": "active"}
    # No lease, no bank call, row untouched.
    assert h.sync_calls == []
    assert h.rpc_calls == []
    assert await h.row() == before
    assert _ms(before["sync_lease_until"]) == 0

  async def test_syncs_as_before_while_the_deadline_is_ahead(self, h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "OPENPAYMENTS_SWITCH_DEADLINE", "2099-01-01")
    assert matches(await h.run(), {"ok": True, "imported": 2})

  async def test_answers_retryable_and_leaves_the_row_alone_when_enable_banking_refuses_the_application_credentials(self, h: Harness) -> None:
    await h.connection(status="error", error_message="old")
    before = await h.row()
    h.sync_error = ProviderCredentialError(401, '{"error":"Unauthorized"}')
    assert matches(await h.run(), {"ok": False, "code": "BANK_SYNC_FAILED", "status": "error"})
    assert h.rpc_calls == []
    # No status flip, no error_message: only the lease claim was written.
    after = await h.row()
    assert {**after, "sync_lease_until": None} == {**before, "sync_lease_until": None}
    assert after["sync_lease_until"] != before["sync_lease_until"]
    assert ("agent-triggered bank sync: application credentials refused", {"connectionId": h.connection_id, "status": 401}) in h.log.calls["warn"]

  async def test_answers_not_found_for_a_connection_outside_the_company_or_a_non_uuid_id(self, h: Harness) -> None:
    assert matches(await h.run(connection_id=str(uuid4())), {"ok": False, "code": "NOT_FOUND"})
    assert matches(await h.run(connection_id="not-a-uuid"), {"ok": False, "code": "NOT_FOUND"})

  async def test_answers_not_found_when_the_caller_is_not_a_member_before_any_lease_or_bank_call(self, h: Harness) -> None:
    await h.session.execute(text("DELETE FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": h.company, "u": h.user})
    assert matches(await h.run(), {"ok": False, "code": "NOT_FOUND"})
    assert _ms((await h.row())["sync_lease_until"]) == 0
    assert h.sync_calls == []

  async def test_refuses_an_expired_or_pending_connection_only_bankid_can_fix_those(self, h: Harness) -> None:
    await h.connection(status="expired")
    assert matches(await h.run(), {"ok": False, "code": "BANK_SYNC_NOT_ACTIVE", "status": "expired"})
    await h.connection(status="pending_selection")
    assert matches(await h.run(), {"ok": False, "code": "BANK_SYNC_NOT_ACTIVE"})
    assert h.sync_calls == []

  async def test_retries_an_errored_connection_and_recovers_it_to_active_on_success(self, h: Harness) -> None:
    await h.connection(status="error", error_message="Banksynkningen misslyckades.")
    result = await h.run()
    assert result["ok"] is True
    assert len(h.rpc_calls) == 1
    assert (await h.row())["status"] == "active"

  async def test_refuses_when_every_account_is_deselected(self, h: Harness) -> None:
    await h.connection(accounts_data=[{"uid": "acc-1", "enabled": False}])
    assert matches(await h.run(), {"ok": False, "code": "BANK_SYNC_NO_ACCOUNTS"})

  async def test_never_fetches_a_mirror_card_account_even_one_an_old_row_still_has_switched_on(self, h: Harness) -> None:
    await h.connection(
      accounts_data=[
        {"uid": "acc-1", "currency": "SEK", "enabled": True, "iban": "SE1"},
        {"uid": "card", "currency": "SEK", "enabled": True, "name": "SVEA_MQ_Debit_B2B"},
      ]
    )
    assert (await h.run())["ok"] is True
    assert [call[3]["uid"] for call in h.sync_calls] == ["acc-1"]

  async def test_counts_a_switched_on_mirror_card_account_as_no_account_to_sync(self, h: Harness) -> None:
    await h.connection(
      accounts_data=[
        {"uid": "acc-1", "currency": "SEK", "enabled": False, "iban": "SE1"},
        {"uid": "card", "currency": "SEK", "enabled": True, "name": "BOKIO_Debit_Business"},
      ]
    )
    assert matches(await h.run(), {"ok": False, "code": "BANK_SYNC_NO_ACCOUNTS"})
    assert h.sync_calls == []

  async def test_answers_retryable_and_leaves_the_row_alone_when_the_connector_hop_fails(self, h: Harness) -> None:
    await h.connection(status="error", error_message="old")
    h.sync_error = ConnectorSyncError(None, "CONNECTOR_TIMEOUT", "aborted")
    result = await h.run()
    assert matches(result, {"ok": False, "code": "BANK_SYNC_FAILED", "status": "error"})
    row = await h.row()
    assert (row["status"], row["error_message"]) == ("error", "old")
    assert any(m == "agent-triggered bank sync: connector hop failed" and f["code"] == "CONNECTOR_TIMEOUT" for m, f in h.log.calls["warn"])

  async def test_flips_the_connection_to_expired_when_the_bank_reports_the_session_dead(self, h: Harness) -> None:
    h.sync_error = SessionExpiredError(401, "consent closed")
    result = await h.run()
    assert matches(result, {"ok": False, "code": "BANK_SESSION_EXPIRED", "status": "expired"})
    row = await h.row()
    assert (row["status"], row["error_message"]) == ("expired", REAUTH_REQUIRED_MESSAGE)

  async def test_suppresses_auto_categorisation_over_a_completed_sie_import_and_for_viewers(self, h: Harness) -> None:
    await h.session.execute(
      text("""INSERT INTO sie_imports (company_id, user_id, filename, file_hash, sie_type, status, fiscal_year_start, fiscal_year_end)
              VALUES (:c, :u, 'books.se', :hash, 4, 'completed', DATE '2026-01-01', DATE '2026-12-31')"""),
      {"c": h.company, "u": h.user, "hash": uuid4().hex},
    )
    await set_role(h.session, UUID(h.company), UUID(h.user), "viewer")
    await h.run()
    options = h.sync_calls[0][7]
    assert (options["skipAutoCategorization"], options["rawInsertOnly"]) == (True, True)


class TestTriggerConnectionSyncFailedEvent:
  """bank_connection.sync_failed (feedback seq 340107)."""

  async def test_emits_one_event_on_the_unknown_branch_with_the_internal_message_never_the_swedish_string(self, h: Harness) -> None:
    h.sync_error = RuntimeError("boom: ECONNRESET")
    result = await h.run()
    assert matches(result, {"ok": False, "code": "BANK_SYNC_FAILED", "status": "active"})
    events = h.bus.of("bank_connection.sync_failed")
    assert len(events) == 1
    assert events[0] == {
      "connectionId": h.connection_id,
      "companyId": h.company,
      "userId": h.user,
      "bankName": "Swedbank",
      "provider": "enable_banking",
      "trigger": "agent",
      "errorClass": "unknown",
      "status": "active",
      "diagnostic": "Error: boom: ECONNRESET",
    }
    assert events[0]["diagnostic"] != SYNC_FAILED_MESSAGE

  async def test_holds_the_lease_for_hours_not_minutes_when_the_bank_answers_429(self, h: Harness) -> None:
    before = await h.row()
    h.sync_error = AspspUnavailableError(429, '{"message":"Consent daily limit 4 is exceeded"}', "rate-limited", None, {"dailyQuota": True})
    result = await h.run()
    # Its own code with the time, the row is left alone, and no renewal advice is written.
    assert matches(
      result,
      {
        "ok": False,
        "code": "BANK_RATE_LIMITED",
        "status": "active",
        "next_allowed_at": iso_ms(NOW + DAILY_QUOTA_COOLDOWN_MS),
        "retry_after_seconds": DAILY_QUOTA_COOLDOWN_MS // 1000,
      },
    )
    row = await h.row()
    assert (row["status"], row["error_message"], row["last_synced_at"]) == ("active", None, before["last_synced_at"])
    assert _ms(row["sync_lease_until"]) == NOW + DAILY_QUOTA_COOLDOWN_MS

  async def test_records_the_429_as_rate_limited_with_the_provider_code_and_the_cooldown_applied(self, h: Harness) -> None:
    h.sync_error = AspspUnavailableError(429, '{"code":429,"error":"ASPSP_RATE_LIMIT_EXCEEDED"}', "rate-limited", None, {"dailyQuota": True})
    await h.run()
    assert matches(
      h.bus.of("bank_connection.sync_failed")[0],
      {
        "errorClass": "rate_limited",
        "trigger": "agent",
        "status": "active",
        "httpStatus": 429,
        "ebCode": "ASPSP_RATE_LIMIT_EXCEEDED",
        "cooldownSeconds": DAILY_QUOTA_COOLDOWN_MS // 1000,
      },
    )

  async def test_answers_bank_rate_limited_from_a_held_cooldown_without_calling_the_bank_or_claiming_the_lease(self, h: Harness) -> None:
    # Held by ANY path: the cron, the web button, or a sibling company sharing this consent.
    until = iso_ms(NOW + 3 * 60 * 60_000)
    await h.connection(sync_lease_until=until)
    result = await h.run()
    assert matches(result, {"ok": False, "code": "BANK_RATE_LIMITED", "next_allowed_at": until, "retry_after_seconds": 3 * 60 * 60})
    assert h.sync_calls == []
    assert _ms((await h.row())["sync_lease_until"]) == NOW + 3 * 60 * 60_000

  async def test_an_ordinary_held_lease_is_still_bank_sync_cooldown_and_a_sync_runs_once_a_cooldown_has_expired(self, h: Harness) -> None:
    await h.connection(sync_lease_until=iso_ms(NOW + SYNC_COOLDOWN_MS - 1000))
    assert matches(await h.run(), {"ok": False, "code": "BANK_SYNC_COOLDOWN"})
    await h.connection(sync_lease_until=iso_ms(NOW - 1000))
    h.sync_result = {"imported": 1, "duplicates": 0, "errors": 0}
    assert (await h.run())["ok"] is True
    assert len(h.sync_calls) == 1

  async def test_emits_session_expired_with_the_http_status_the_envelope_code_and_the_post_handling_status(self, h: Harness) -> None:
    h.sync_error = SessionExpiredError(401, '{"code":"SESSION_EXPIRED","message":"Session has expired"}')
    result = await h.run()
    assert matches(result, {"ok": False, "code": "BANK_SESSION_EXPIRED", "status": "expired"})
    events = h.bus.of("bank_connection.sync_failed")
    assert len(events) == 1
    assert matches(events[0], {"errorClass": "session_expired", "status": "expired", "httpStatus": 401, "ebCode": "SESSION_EXPIRED"})
    assert events[0]["diagnostic"] != REAUTH_REQUIRED_MESSAGE
    assert events[0]["diagnostic"] == "SessionExpiredError: bank session expired (HTTP 401)"

  async def test_emits_connector_with_the_connector_code_and_a_failing_bus_never_changes_the_sync_outcome(self, h: Harness) -> None:
    h.sync_error = ConnectorSyncError(502, "CONNECTOR_UPSTREAM_ERROR", "body never in the event")
    h.bus.error = RuntimeError("bus down")
    result = await h.run()
    assert matches(result, {"ok": False, "code": "BANK_SYNC_FAILED", "status": "active"})
    events = h.bus.of("bank_connection.sync_failed")
    assert len(events) == 1
    assert matches(events[0], {"errorClass": "connector", "status": "active", "httpStatus": 502, "ebCode": "CONNECTOR_UPSTREAM_ERROR"})
    assert "body never in the event" not in str(events[0])
    # The row is left alone: no status flip on a connector hop failure.
    assert (await h.row())["status"] == "active"
