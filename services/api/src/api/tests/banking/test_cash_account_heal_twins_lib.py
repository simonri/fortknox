"""Port of src/lib/cash-accounts/__tests__/heal-twins.test.ts (16 cases, 33 rows): the twin-repair wrappers
(api.cash_accounts.heal_twins).

The TS mocked `supabase.rpc` and asserted the RPC names and arguments; here each RPC (plan_cash_account_twins,
heal_cash_account_twins, verify_cash_account_twin_repair on api.cash_accounts.service, report_historical_cash_twin_repairs
on api.reports.service; the first three are ported in api.cash_accounts.twin_repair, the reports one is still a stub)
is replaced on its module by a recorder, so these cases pin the wrappers alone. The TS's
"no `from()` call" is that recorder being the only database access the wrapper makes. getTwinRepairReceipt read
processing_history through `from()`; here it reads a real row.
"""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from api.cash_accounts import heal_twins
from api.cash_accounts import service as cash_accounts_service
from api.cash_accounts.heal_twins import get_twin_repair_receipt, heal_twin_cash_accounts, report_historical_twin_repairs, verify_twin_repair
from api.cash_accounts.manage import CashAccountRpcError
from api.common.port_stub import PortStub
from api.models.platform import ProcessingHistory
from api.reports import service as reports_service
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

COMPANY_ID = "123e4567-e89b-12d3-a456-426614174000"
OPERATION_ID = "123e4567-e89b-12d3-a456-426614174001"
FINGERPRINT = "a" * 64
ACTOR = {"type": "system", "id": OPERATION_ID, "label": "twin repair"}
WRITE = {"dryRun": False, "expectedFingerprint": FINGERPRINT, "operationId": OPERATION_ID, "actor": ACTOR}
PLAN = {"companyId": COMPANY_ID, "dryRun": True, "fingerprint": FINGERPRINT, "groups": []}
RECEIPT = {**PLAN, "dryRun": False, "operationId": OPERATION_ID}


class Rpcs:
  def __init__(self, monkeypatch: pytest.MonkeyPatch, data: Any = None, error: Exception | None = None) -> None:
    self.calls: list[tuple[str, dict[str, Any]]] = []
    self.data = data
    self.error = error

    def recorder(name: str, params: tuple[str, ...]) -> Any:
      async def rpc(_session: Any, *args: Any) -> Any:
        self.calls.append((name, dict(zip(params, args, strict=True))))
        if self.error is not None:
          raise self.error
        return self.data

      return rpc

    monkeypatch.setattr(cash_accounts_service, "plan_cash_account_twins", recorder("plan_cash_account_twins", ("p_company_id",)))
    monkeypatch.setattr(
      cash_accounts_service,
      "heal_cash_account_twins",
      recorder("heal_cash_account_twins", ("p_company_id", "p_expected_fingerprint", "p_operation_id", "p_actor")),
    )
    monkeypatch.setattr(
      cash_accounts_service, "verify_cash_account_twin_repair", recorder("verify_cash_account_twin_repair", ("p_company_id", "p_operation_id"))
    )
    monkeypatch.setattr(
      reports_service, "report_historical_cash_twin_repairs", recorder("report_historical_cash_twin_repairs", ("p_company_id", "p_started_event_id"))
    )


class TestHealTwinCashAccounts:
  async def test_uses_the_database_plan_without_any_writes_during_review(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    rpc = Rpcs(monkeypatch, PLAN)
    assert await heal_twin_cash_accounts(session, COMPANY_ID, {"dryRun": True}) == PLAN
    assert rpc.calls == [("plan_cash_account_twins", {"p_company_id": COMPANY_ID})]

  async def test_passes_the_same_reviewed_fingerprint_and_stable_operation_id_on_every_retry(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    rpc = Rpcs(monkeypatch, RECEIPT)
    assert await heal_twin_cash_accounts(session, COMPANY_ID, WRITE) == RECEIPT
    assert await heal_twin_cash_accounts(session, COMPANY_ID, WRITE) == RECEIPT
    assert rpc.calls[0] == (
      "heal_cash_account_twins",
      {"p_company_id": COMPANY_ID, "p_expected_fingerprint": FINGERPRINT, "p_operation_id": OPERATION_ID, "p_actor": ACTOR},
    )
    assert rpc.calls[1] == rpc.calls[0]

  async def test_propagates_database_conflicts_without_separate_audit_or_repair_writes(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    rpc = Rpcs(monkeypatch, error=CashAccountRpcError("plan changed", "PT409"))
    with pytest.raises(Exception) as caught:
      await heal_twin_cash_accounts(session, COMPANY_ID, WRITE)
    assert getattr(caught.value, "code", None) == "PT409"
    assert str(caught.value) == "cash account twin repair failed: plan changed"
    assert [name for name, _ in rpc.calls] == ["heal_cash_account_twins"]

  @pytest.mark.parametrize(
    "data",
    [None, {**RECEIPT, "companyId": "another"}, {**RECEIPT, "operationId": "another"}, {**RECEIPT, "fingerprint": "old"}],
    ids=["null", "company", "operation", "fingerprint"],
  )
  async def test_rejects_an_invalid_completion_acknowledgement(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, data: Any) -> None:
    Rpcs(monkeypatch, data)
    with pytest.raises(Exception, match="missing or invalid acknowledgement"):
      await heal_twin_cash_accounts(session, COMPANY_ID, WRITE)

  async def test_preserves_the_actor_pii_boundary_before_execution(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    rpc = Rpcs(monkeypatch, RECEIPT)
    with pytest.raises(Exception, match="actor.label contains PII"):
      await heal_twin_cash_accounts(session, COMPANY_ID, {**WRITE, "actor": {"type": "user", "id": COMPANY_ID, "label": "900101-1234"}})
    assert rpc.calls == []


class TestGetTwinRepairReceipt:
  @pytest.mark.parametrize("stored", [False, True], ids=["none", "completed"])
  async def test_recovers_by_company_and_operation_without_finding_twins(self, session: AsyncSession, company: UUID, stored: bool) -> None:
    operation = "223e4567-e89b-12d3-a456-426614174001"
    receipt = {**RECEIPT, "companyId": str(company), "operationId": operation}
    if stored:
      await session.execute(
        insert(ProcessingHistory).values(
          event_id=UUID(operation),
          company_id=company,
          correlation_id=UUID(operation),
          aggregate_type="System",
          aggregate_id=company,
          event_type="CashAccountTwinsMerged",
          payload={"phase": "completed", "result": receipt},
          payload_schema_version=1,
          actor=ACTOR,
          occurred_at=datetime.now(UTC),
        )
      )
    assert await get_twin_repair_receipt(session, str(company), operation) == (receipt if stored else None)
    # Scoped: another company's view of the same event id is nothing.
    assert await get_twin_repair_receipt(session, COMPANY_ID, operation) is None


VERIFIED = {
  "companyId": COMPANY_ID,
  "operationId": OPERATION_ID,
  "status": "consistent",
  "receiptPhase": "completed",
  "issues": [],
  "routingIssues": [],
  "cashAccountsChecked": 2,
  "transactionsChecked": 1,
  "journalsChecked": 0,
  "verifiedAt": "2026-09-21T16:00:00Z",
}


class TestVerifyTwinRepair:
  async def test_checks_a_specific_operation_without_relying_on_remaining_twins(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    rpc = Rpcs(monkeypatch, VERIFIED)
    assert await verify_twin_repair(session, COMPANY_ID, OPERATION_ID) == VERIFIED
    assert rpc.calls == [("verify_cash_account_twin_repair", {"p_company_id": COMPANY_ID, "p_operation_id": OPERATION_ID})]

  @pytest.mark.parametrize("status", ["changed", "insufficient-evidence"])
  async def test_preserves_the_database_outcome(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, status: str) -> None:
    Rpcs(monkeypatch, {**VERIFIED, "status": status})
    assert (await verify_twin_repair(session, COMPANY_ID, OPERATION_ID))["status"] == status

  async def test_preserves_a_missing_receipt_error(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    Rpcs(monkeypatch, error=CashAccountRpcError("receipt missing", "P0002"))
    with pytest.raises(Exception) as caught:
      await verify_twin_repair(session, COMPANY_ID, OPERATION_ID)
    assert getattr(caught.value, "code", None) == "P0002"
    assert str(caught.value) == "cash account twin verification failed: receipt missing"

  @pytest.mark.parametrize(
    "data",
    [
      None,
      {**VERIFIED, "companyId": "other"},
      {**VERIFIED, "operationId": "other"},
      {**VERIFIED, "status": "unknown"},
      {**VERIFIED, "routingIssues": None},
    ],
    ids=["null", "company", "operation", "status", "routing"],
  )
  async def test_rejects_an_invalid_verification_response(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, data: Any) -> None:
    Rpcs(monkeypatch, data)
    with pytest.raises(Exception, match="missing or invalid acknowledgement"):
      await verify_twin_repair(session, COMPANY_ID, OPERATION_ID)


REPORT = {
  "companyId": COMPANY_ID,
  "startedEventId": OPERATION_ID,
  "startedAt": "2026-09-01T00:00:00Z",
  "observedAt": "2026-09-22T00:00:00Z",
  "classification": "partial",
  "completionRecords": [],
  "limitations": ["original-transaction-ids-and-bindings-not-recorded"],
  "issues": [{"kind": "retirement-incomplete"}],
  "retired": [],
  "route": {},
}


class TestHistoricalRecoveryReports:
  async def test_inventories_started_only_events_without_querying_twin_discovery_or_writing_history(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    rpc = Rpcs(monkeypatch, [REPORT])
    assert await report_historical_twin_repairs(session) == [REPORT]
    assert rpc.calls == [("report_historical_cash_twin_repairs", {"p_company_id": None, "p_started_event_id": None})]

  @pytest.mark.parametrize("classification", ["consistent-with-completion", "partial", "contradictory", "insufficient-evidence"])
  async def test_preserves_the_classification_and_its_limitations(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, classification: str) -> None:
    rpc = Rpcs(monkeypatch, [{**REPORT, "classification": classification}])
    result = await report_historical_twin_repairs(session, COMPANY_ID, OPERATION_ID)
    assert result[0] == {**REPORT, "classification": classification}
    assert rpc.calls == [("report_historical_cash_twin_repairs", {"p_company_id": UUID(COMPANY_ID), "p_started_event_id": UUID(OPERATION_ID)})]

  async def test_accepts_an_empty_inventory_when_there_are_no_started_only_events(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    Rpcs(monkeypatch, [])
    assert await report_historical_twin_repairs(session, COMPANY_ID) == []

  async def test_requires_company_scope_when_inspecting_one_historical_event(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    rpc = Rpcs(monkeypatch, [REPORT])
    with pytest.raises(Exception, match="requires a company"):
      await report_historical_twin_repairs(session, None, OPERATION_ID)
    assert rpc.calls == []

  @pytest.mark.parametrize("code", ["P0002", "42501"])
  async def test_propagates_the_refusal_without_any_writes(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, code: str) -> None:
    Rpcs(monkeypatch, error=CashAccountRpcError("Refused", code))
    with pytest.raises(Exception) as caught:
      await report_historical_twin_repairs(session, COMPANY_ID, OPERATION_ID)
    assert getattr(caught.value, "code", None) == code

  @pytest.mark.parametrize(
    "data",
    [
      None,
      [],
      [{**REPORT, "companyId": "other"}],
      [{**REPORT, "startedEventId": "other"}],
      [{**REPORT, "classification": "completed"}],
      [{k: v for k, v in REPORT.items() if k != "limitations"}],
    ],
    ids=["null", "empty-for-one-event", "company", "event", "classification", "no-limitations"],
  )
  async def test_refuses_invalid_or_unscoped_report(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, data: Any) -> None:
    Rpcs(monkeypatch, data)
    with pytest.raises(Exception, match="missing or invalid report"):
      await report_historical_twin_repairs(session, COMPANY_ID, OPERATION_ID)


async def test_the_module_reads_the_rpcs_at_call_time() -> None:
  # The wrappers reach the RPCs through their modules, so the SQL ports replace the stubs without touching them.
  assert heal_twins.cash_accounts_service is cash_accounts_service
  assert heal_twins.reports_service is reports_service


class TestOnlyDatabaseRefusalsAreWrapped:
  """Not a TS case: the TS wrapped only the RPC's returned `{ error }`. A PortStub or a programming error is not a
  database refusal, so it propagates as itself instead of as 'cash account twin ... failed: ...'."""

  @pytest.mark.parametrize("error", [PortStub("function:report_historical_cash_twin_repairs"), ValueError("bug")], ids=["port-stub", "bug"])
  @pytest.mark.parametrize("call", ["plan", "heal", "verify", "report"])
  async def test_propagates_a_non_refusal_unwrapped(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, error: Exception, call: str) -> None:
    Rpcs(monkeypatch, error=error)
    with pytest.raises(type(error)) as caught:
      if call == "plan":
        await heal_twin_cash_accounts(session, COMPANY_ID, {"dryRun": True})
      elif call == "heal":
        await heal_twin_cash_accounts(session, COMPANY_ID, WRITE)
      elif call == "verify":
        await verify_twin_repair(session, COMPANY_ID, OPERATION_ID)
      else:
        await report_historical_twin_repairs(session, COMPANY_ID, OPERATION_ID)
    assert caught.value is error


class TestUuidParametersAsPostgrestCastThem:
  """Not a TS case: the TS sent its ids to the RPC as strings, so null was the unscoped report and any other string
  had to be a uuid, or the RPC answered 22P02, wrapped as 'historical cash twin inspection failed: ...'."""

  @pytest.mark.parametrize(
    ("company_id", "started_event_id", "bad"),
    [("", None, ""), ("not-a-uuid", None, "not-a-uuid"), (COMPANY_ID, "nope", "nope")],
    ids=["empty", "company", "event"],
  )
  async def test_refuses_a_non_uuid_string_as_the_rpc_did(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, company_id: str, started_event_id: str | None, bad: str
  ) -> None:
    rpc = Rpcs(monkeypatch, [])
    with pytest.raises(Exception) as caught:
      await report_historical_twin_repairs(session, company_id, started_event_id)
    assert str(caught.value) == f'historical cash twin inspection failed: invalid input syntax for type uuid: "{bad}"'
    assert getattr(caught.value, "code", None) == "22P02"
    assert rpc.calls == []

  async def test_a_trailing_newline_is_no_fingerprint(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    # The JS regex /^[0-9a-f]{64}$/ refuses "<64 hex>\n"; Python's `$` alone would accept it.
    Rpcs(monkeypatch, {**PLAN, "fingerprint": FINGERPRINT + "\n"})
    with pytest.raises(RuntimeError, match="missing or invalid acknowledgement"):
      await heal_twin_cash_accounts(session, COMPANY_ID, {"dryRun": True})
