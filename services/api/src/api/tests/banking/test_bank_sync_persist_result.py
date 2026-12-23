"""Port of src/lib/bank-sync/__tests__/persist-sync-result.test.ts (12 cases): persistBankSyncResult,
persistBankSyncFailure and persistBankRouteNeedsConfiguration (api.transactions.bank_sync, ported early by
banking.api.01).

persistBankSyncResult's cases replace the persist_bank_sync_result RPC, as the TS mocked `supabase.rpc`. The
persist_bank_sync_failure RPC and the advice write are one SQL statement each in the port, so their cases run on real
rows: the TS's rpc/chain argument assertions become the rows the call changes and the ones it must leave alone, and a
queued `{ error }` is a statement the database refuses (`refuse`). The failure half's "missing acknowledgement" (a
non-boolean RPC answer) has no Python counterpart: the port's statement always answers a bool; the error half of that
case is kept.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.cash_accounts.manage import CashAccountRpcError
from api.models.user import User
from api.tests.banking.conftest import refuse
from api.tests.tenancy.conftest import make_company
from api.transactions import bank_sync
from api.transactions.bank_sync import BankSyncResultObsoleteError, persist_bank_route_needs_configuration, persist_bank_sync_failure, persist_bank_sync_result
from api.transactions.ingest_route import BANK_ROUTE_NEEDS_CONFIGURATION_MESSAGE
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

INPUT: dict[str, Any] = {
  "companyId": "company",
  "connectionId": "connection",
  "sessionId": "session",
  "startedAt": "2026-09-21T10:00:00Z",
  "completedAt": "2026-09-21T10:01:00Z",
  "accounts": [{"uid": "uid", "balance": 25, "balance_updated_at": "2026-09-21T10:01:00Z"}],
}


class Rpc:
  def __init__(self, monkeypatch: pytest.MonkeyPatch, data: Any = None, error: Exception | None = None) -> None:
    self.calls: list[dict[str, Any]] = []

    async def rpc(_session: Any, company_id: Any, connection_id: Any, session_id: Any, started: Any, completed: Any, accounts: Any, initial: Any) -> Any:
      self.calls.append(
        {
          "p_company_id": company_id,
          "p_connection_id": connection_id,
          "p_session_id": session_id,
          "p_started_at": started,
          "p_completed_at": completed,
          "p_accounts": accounts,
          "p_initial_sync": initial,
        }
      )
      if error is not None:
        raise error
      return data

    monkeypatch.setattr(bank_sync, "persist_bank_sync_result_rpc", rpc)


class TestPersistBankSyncResult:
  async def test_sends_only_sync_owned_account_fields(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    rpc = Rpc(monkeypatch, {"applied": True})
    await persist_bank_sync_result(
      session, {**INPUT, "accounts": [{**INPUT["accounts"][0], "ledger_account": "1931", "enabled": False, "iban": "private", "name": "private"}]}
    )
    assert rpc.calls == [
      {
        "p_company_id": "company",
        "p_connection_id": "connection",
        "p_session_id": "session",
        "p_started_at": INPUT["startedAt"],
        "p_completed_at": INPUT["completedAt"],
        "p_accounts": INPUT["accounts"],
        "p_initial_sync": None,
      }
    ]

  async def test_preserves_explicit_null_available_balance_and_history_dedup_evidence(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    rpc = Rpc(monkeypatch, {"applied": True})
    await persist_bank_sync_result(
      session, {**INPUT, "accounts": [{"uid": "uid", "available_balance": None, "accepted_history_days": 90, "dedup_scope": "scope"}]}
    )
    assert rpc.calls[0]["p_accounts"] == [{"uid": "uid", "available_balance": None, "accepted_history_days": 90, "dedup_scope": "scope"}]

  async def test_passes_the_banks_day_and_type_with_the_balance_and_an_explicit_null_that_clears_it(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    rpc = Rpc(monkeypatch, {"applied": True})
    accounts = [
      {**INPUT["accounts"][0], "balance_reference": {"date": "2026-09-20", "type": "closingBooked"}},
      {"uid": "other", "balance": 5, "balance_updated_at": INPUT["completedAt"], "balance_reference": None},
    ]
    await persist_bank_sync_result(session, {**INPUT, "accounts": accounts})
    assert rpc.calls[0]["p_accounts"] == accounts

  async def test_passes_initial_backfill_evidence_without_accepting_arbitrary_fields(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    rpc = Rpc(monkeypatch, {"applied": True})
    initial = {"requestedFrom": "2026-06-23", "returnedMin": "2026-08-01", "returnedMax": "2026-09-21", "lookbackDays": 90}
    await persist_bank_sync_result(session, {**INPUT, "initialSync": initial})
    assert rpc.calls[0]["p_initial_sync"] == {"requested_from": "2026-06-23", "returned_min": "2026-08-01", "returned_max": "2026-09-21", "lookback_days": 90}

  async def test_does_not_report_an_obsolete_connection_snapshot_as_persisted(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    Rpc(monkeypatch, {"applied": False, "reason": "session_changed"})
    with pytest.raises(BankSyncResultObsoleteError, match="session_changed"):
      await persist_bank_sync_result(session, INPUT)

  async def test_surfaces_database_failures_instead_of_advancing_a_successful_caller(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    Rpc(monkeypatch, error=CashAccountRpcError("statement timeout", "57014"))
    with pytest.raises(Exception) as caught:
      await persist_bank_sync_result(session, INPUT)
    assert getattr(caught.value, "code", None) == "57014"

  async def test_rejects_an_absent_database_acknowledgement(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    Rpc(monkeypatch, {})
    with pytest.raises(BankSyncResultObsoleteError, match="missing_acknowledgement"):
      await persist_bank_sync_result(session, INPUT)


async def _connection(session: AsyncSession, company: UUID, user: User, **columns: Any) -> UUID:
  values: dict[str, Any] = {
    "id": uuid4(),
    "user_id": user.id,
    "company_id": company,
    "bank_name": "Testbanken",
    "status": "active",
    "session_id": "session",
    **columns,
  }
  cols = ", ".join(values)
  await session.execute(text(f"INSERT INTO bank_connections ({cols}) VALUES ({', '.join(':' + k for k in values)})"), values)
  return values["id"]


async def _row(session: AsyncSession, connection_id: UUID) -> dict[str, Any]:
  found = await session.execute(
    text("SELECT status, error_message, sync_result_started_at, session_id FROM bank_connections WHERE id = :id"), {"id": connection_id}
  )
  return dict(found.mappings().one())


def _failure(company: UUID, connection_id: UUID, **overrides: Any) -> dict[str, Any]:
  return {**INPUT, "companyId": company, "connectionId": connection_id, "status": "expired", "message": "Session expired", **overrides}


class TestPersistBankSyncFailure:
  async def test_passes_the_observed_session_and_attempt_to_the_failure_write(self, session: AsyncSession, company: UUID, user: User) -> None:
    connection_id = await _connection(session, company, user)
    assert await persist_bank_sync_failure(session, _failure(company, connection_id)) is True
    row = await _row(session, connection_id)
    assert (row["status"], row["error_message"], row["session_id"]) == ("expired", "Session expired", "session")
    assert row["sync_result_started_at"].isoformat() == "2026-09-21T10:00:00+00:00"

  async def test_reports_an_obsolete_failure_without_claiming_it_changed_the_connection(self, session: AsyncSession, company: UUID, user: User) -> None:
    # The connection moved to another session after the attempt started.
    connection_id = await _connection(session, company, user, session_id="newer-session")
    assert await persist_bank_sync_failure(session, _failure(company, connection_id)) is False
    assert (await _row(session, connection_id))["status"] == "active"

  async def test_surfaces_database_errors(self, session: AsyncSession, company: UUID, user: User) -> None:
    connection_id = await _connection(session, company, user)
    async with refuse(session, "bank_connections", "UPDATE", "timeout", "57014"):
      with pytest.raises(Exception) as caught:
        await persist_bank_sync_failure(session, _failure(company, connection_id))
    assert getattr(caught.value, "code", None) == "57014"


class TestPersistBankRouteNeedsConfiguration:
  async def test_writes_only_the_advice_scoped_to_the_live_row_of_the_company(self, session: AsyncSession, company: UUID, user: User) -> None:
    target = await _connection(session, company, user, status="error", error_message="old")
    other_company = await make_company(session, user)
    foreign = await _connection(session, other_company, user)
    expired = await _connection(session, company, user, status="expired", session_id=None)
    superseded = await _connection(session, company, user, superseded_by=target)
    await persist_bank_route_needs_configuration(session, {"companyId": company, "connectionId": target})
    row = await _row(session, target)
    assert (row["status"], row["error_message"], row["sync_result_started_at"]) == ("error", BANK_ROUTE_NEEDS_CONFIGURATION_MESSAGE, None)
    for untouched, company_id in ((foreign, company), (expired, company), (superseded, company)):
      await persist_bank_route_needs_configuration(session, {"companyId": company_id, "connectionId": untouched})
      assert (await _row(session, untouched))["error_message"] is None

  async def test_keeps_the_database_error_identity(self, session: AsyncSession, company: UUID, user: User) -> None:
    connection_id = await _connection(session, company, user)
    async with refuse(session, "bank_connections", "UPDATE", "denied", "42501"):
      with pytest.raises(Exception) as caught:
        await persist_bank_route_needs_configuration(session, {"companyId": company, "connectionId": connection_id})
    assert getattr(caught.value, "code", None) == "42501"
