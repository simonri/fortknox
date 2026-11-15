"""Port of tests/pg/cash-twin-historical-recovery.pg.test.ts: the read-only inspection of CashAccountTwinsMerged
started events that never recorded their completion (inspect_historical_cash_twin_repair) and the inventory over
them (report_historical_cash_twin_repairs).

Both RPCs are python_service. report_historical_cash_twin_repairs is reports'; inspect_historical_cash_twin_repair is
its helper and moves with it (PLAN 4.1 step 5); its db_objects row's module is reports too, through the
historical_cash_twin keyword in modules.toml (DECISIONS 2026-11-15).
The cases also drive banking's promote_psd2_cash_account and plan_cash_account_twins and bookkeeping's
commit_journal_entry, so every case waits for those ports (needs_stub) and calls them as the trusted server path the
RPCs' service-role caller was.

Dropped under PLAN 4.1 step 4: 'denies both historical report functions to anon/authenticated' (no such roles; the
API is the only database client). 'allows service inspection while enforcing explicit company scope' keeps both of
its assertions on the one server path. 'runs in a read-only transaction' runs the inspection in a read-only
subtransaction of the test's own.
"""

import copy
import json
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.service import commit_journal_entry
from api.cash_accounts.service import plan_cash_account_twins, promote_psd2_cash_account
from api.reports.service import inspect_historical_cash_twin_repair, report_historical_cash_twin_repairs
from api.tests.fixtures.pg import Seeded, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [
  pytest.mark.asyncio,
  pytest.mark.needs_stub("api.reports.service.inspect_historical_cash_twin_repair"),
  pytest.mark.needs_stub("api.reports.service.report_historical_cash_twin_repairs"),
  pytest.mark.needs_stub("api.cash_accounts.service.promote_psd2_cash_account"),
]

IBAN = "SE0000000000000000000111"
UID = "historical-provider-uid"
SESSION = "historical-provider-session"
ACTOR = {"type": "system", "label": "PG historical recovery"}


class Fixture:
  """The TS file's beforeEach: a bank connection routing UID to 1931, the manual keeper 1930 and its PSD2 twin 1931
  with one transaction on the twin."""

  def __init__(self, session: AsyncSession, owner: Seeded) -> None:
    self.session = session
    self.owner = owner
    self.keeper_id, self.twin_id, self.connection_id = uuid4(), uuid4(), uuid4()
    self.started_id, self.transaction_id = uuid4(), uuid4()

  async def seed(self) -> None:
    s, o = self.session, self.owner
    await s.execute(
      text("""
        INSERT INTO bank_connections (id, company_id, user_id, provider, session_id, status, accounts_data)
        VALUES (:id, :c, :u, 'seb-se', :session, 'active', CAST(:accounts AS jsonb))
      """),
      {
        "id": self.connection_id,
        "c": o.company_id,
        "u": o.user_id,
        "session": SESSION,
        "accounts": json.dumps([{"uid": UID, "currency": "SEK", "iban": IBAN, "ledger_account": "1931", "enabled": True}]),
      },
    )
    await s.execute(
      text(
        "INSERT INTO cash_accounts (id, company_id, ledger_account, currency, iban, is_primary, source) VALUES (:id, :c, '1930', 'SEK', :iban, true, 'manual')"
      ),
      {"id": self.keeper_id, "c": o.company_id, "iban": IBAN},
    )
    await s.execute(
      text("""
        INSERT INTO cash_accounts (id, company_id, ledger_account, currency, iban, bank_connection_id, external_uid)
        VALUES (:id, :c, '1931', 'SEK', :iban, :conn, :uid)
      """),
      {"id": self.twin_id, "c": o.company_id, "iban": IBAN, "conn": self.connection_id, "uid": UID},
    )
    await s.execute(
      text("""
        INSERT INTO transactions (id, company_id, user_id, date, amount, currency, description, cash_account_id)
        VALUES (:id, :c, :u, '2026-06-01', -100, 'SEK', 'Private description must not appear in recovery report', :cash)
      """),
      {"id": self.transaction_id, "c": o.company_id, "u": o.user_id, "cash": self.twin_id},
    )

  def intent(self) -> dict[str, Any]:
    return {
      "phase": "started",
      "keeper": {"id": str(self.keeper_id), "ledger_account": "1930"},
      "live_row_id": str(self.twin_id),
      "bank_connection_id": str(self.connection_id),
      "sync_ledger_before": "1931",
      "sync_ledger_after": "1930",
      "plan_fingerprint": "ce4519b1b7a2",
      "retired": [{"id": str(self.twin_id), "ledger_account": "1931", "movable": 1, "staying": 0, "outcome": "rekeyed-into-keeper"}],
    }

  async def record(self, payload: Any = None, event_id: UUID | None = None, cause: UUID | None = None, company: UUID | None = None) -> None:
    event_id = event_id or self.started_id
    company = company or self.owner.company_id
    await self.session.execute(
      text("""
        INSERT INTO processing_history (event_id, company_id, correlation_id, causation_id,
                                        aggregate_type, aggregate_id, event_type, payload, actor, occurred_at)
        VALUES (:id, :c, :id, :cause, 'System', :c, 'CashAccountTwinsMerged', CAST(:payload AS jsonb), CAST(:actor AS jsonb), '2026-09-01T00:00:00Z')
      """),
      {"id": event_id, "c": company, "cause": cause, "payload": json.dumps(self.intent() if payload is None else payload), "actor": json.dumps(ACTOR)},
    )

  async def inspect(self, company: UUID | None = None, event_id: UUID | None = None) -> dict[str, Any]:
    return await inspect_historical_cash_twin_repair(self.session, company or self.owner.company_id, event_id or self.started_id)

  async def inventory(self, company: UUID | None | bool = True, event_id: UUID | None = None) -> list[dict[str, Any]]:
    return await report_historical_cash_twin_repairs(self.session, self.owner.company_id if company is True else company, event_id)  # type: ignore[arg-type]

  async def finish(self) -> dict[str, Any]:
    return await promote_psd2_cash_account(
      self.session,
      self.owner.company_id,
      {
        "bank_connection_id": str(self.connection_id),
        "external_uid": UID,
        "expected_session_id": SESSION,
        "currency": "SEK",
        "ledger_account": "1930",
        "iban": IBAN,
        "enabled": True,
        "reuse_cash_account_id": str(self.keeper_id),
      },
    )

  async def state(self) -> Any:
    return (
      await self.session.execute(
        text("""
          SELECT jsonb_build_object(
            'cash', (SELECT jsonb_agg(to_jsonb(c) ORDER BY id) FROM cash_accounts c WHERE company_id = :c),
            'connections', (SELECT jsonb_agg(to_jsonb(b) ORDER BY id) FROM bank_connections b WHERE company_id = :c),
            'transactions', (SELECT jsonb_agg(to_jsonb(t) ORDER BY id) FROM transactions t WHERE company_id = :c),
            'history', (SELECT jsonb_agg(to_jsonb(h) ORDER BY event_id) FROM processing_history h WHERE company_id = :c))
        """),
        {"c": self.owner.company_id},
      )
    ).scalar_one()

  async def sql(self, statement: str, **params: Any) -> None:
    await self.session.execute(text(statement), params)


@pytest_asyncio.fixture
async def fx(session: AsyncSession) -> Fixture:
  fixture = Fixture(session, await seed_company(session))
  await fixture.seed()
  return fixture


def _subset(actual: Any, expected: Any) -> bool:
  """vitest's toMatchObject: every expected key present with a matching value; arrays match element-wise."""
  if isinstance(expected, dict):
    return isinstance(actual, dict) and all(k in actual and _subset(actual[k], v) for k, v in expected.items())
  if isinstance(expected, list):
    return isinstance(actual, list) and len(actual) == len(expected) and all(_subset(a, e) for a, e in zip(actual, expected, strict=True))
  return actual == expected


class TestHistoricalStartedEventInspection:
  async def test_describes_an_unchanged_old_operation_as_incomplete_without_changing_history_or_business_rows(self, fx: Fixture) -> None:
    await fx.record()
    before = await fx.state()
    report = await fx.inspect()
    assert _subset(
      report,
      {
        "companyId": str(fx.owner.company_id),
        "startedEventId": str(fx.started_id),
        "classification": "partial",
        "completionRecords": [],
        "retired": [{"id": str(fx.twin_id), "currentMovable": 1, "hasProviderClaim": True}],
      },
    )
    kinds = [issue["kind"] for issue in report["issues"]]
    for kind in ("route-still-at-recorded-before-state", "keeper-provider-handover-incomplete", "retirement-incomplete"):
      assert kind in kinds
    assert await fx.state() == before

  async def test_detects_a_route_first_interrupted_prefix_without_relying_on_duplicate_discovery(self, fx: Fixture) -> None:
    await fx.record()
    await fx.sql("""UPDATE bank_connections SET accounts_data = jsonb_set(accounts_data, '{0,ledger_account}', '"1930"') WHERE id = :id""", id=fx.connection_id)
    report = await fx.inspect()
    assert report["classification"] == "partial"
    assert _subset(report["route"], {"currentLedger": "1930", "keeperOwnsUid": False})
    assert {"kind": "keeper-provider-handover-incomplete", "id": str(fx.keeper_id)} in report["issues"]

  @pytest.mark.needs_stub("api.cash_accounts.service.plan_cash_account_twins")
  async def test_finds_a_consistent_current_result_after_all_duplicate_rows_disappear_without_inventing_a_commit_proof(self, fx: Fixture) -> None:
    await fx.record()
    await fx.finish()
    assert (await plan_cash_account_twins(fx.session, fx.owner.company_id))["groups"] == []
    report = await fx.inspect()
    assert _subset(
      report, {"classification": "consistent-with-completion", "issues": [], "completionRecords": [], "retired": [{"id": str(fx.twin_id), "exists": False}]}
    )
    for limitation in ("current-state-only", "original-transaction-ids-and-bindings-not-recorded", "no-historical-completion-time-inferred"):
      assert limitation in report["limitations"]
    assert "completedAt" not in report
    assert [row["startedEventId"] for row in await fx.inventory()] == [str(fx.started_id)]

  async def test_does_not_present_planned_movement_counts_as_proof_that_those_exact_transactions_moved(self, fx: Fixture) -> None:
    planned = fx.intent()
    planned["retired"][0]["movable"] = 999
    await fx.record(planned)
    await fx.finish()
    report = await fx.inspect()
    assert report["retired"][0]["plannedMovable"] == 999
    assert "original-transaction-ids-and-bindings-not-recorded" in report["limitations"]
    assert "movedTransactions" not in report

  async def test_keeps_legitimately_retained_manual_rows_in_a_consistent_result(self, fx: Fixture) -> None:
    planned = fx.intent()
    planned["live_row_id"] = str(fx.keeper_id)
    planned["retired"][0]["outcome"] = "kept-manual"
    planned["retired"][0]["movable"] = 0
    await fx.finish()
    await fx.sql(
      "INSERT INTO cash_accounts (id, company_id, ledger_account, currency, iban, source) VALUES (:id, :c, '1931', 'SEK', :iban, 'manual')",
      id=fx.twin_id,
      c=fx.owner.company_id,
      iban=IBAN,
    )
    await fx.record(planned)
    assert _subset(
      await fx.inspect(), {"classification": "consistent-with-completion", "retired": [{"exists": True, "hasProviderClaim": False, "currentMovable": 0}]}
    )

  @pytest.mark.parametrize(
    "problem", ["keeper-missing", "keeper-ledger", "retained-missing", "outside-route", "physical-route", "physical-retired", "enabled-mismatch"]
  )
  async def test_classifies_a_contradiction_against_the_recorded_intent(self, fx: Fixture, problem: str) -> None:
    planned = fx.intent()
    if problem == "retained-missing":
      planned["retired"][0]["outcome"] = "kept-manual"
    await fx.record(planned)
    if problem == "keeper-missing":
      await fx.sql("DELETE FROM cash_accounts WHERE id = :id", id=fx.keeper_id)
    if problem == "keeper-ledger":
      await fx.sql("UPDATE cash_accounts SET ledger_account = '1939' WHERE id = :id", id=fx.keeper_id)
    if problem == "retained-missing":
      await fx.finish()
    if problem == "outside-route":
      await fx.sql(
        """UPDATE bank_connections SET accounts_data = jsonb_set(accounts_data, '{0,ledger_account}', '"1939"') WHERE id = :id""", id=fx.connection_id
      )
    if problem == "physical-route":
      await fx.sql("""UPDATE bank_connections SET accounts_data = jsonb_set(accounts_data, '{0,iban}', '"SE9999"') WHERE id = :id""", id=fx.connection_id)
    if problem == "physical-retired":
      await fx.sql("UPDATE cash_accounts SET iban = 'SE9999' WHERE id = :id", id=fx.twin_id)
    if problem == "enabled-mismatch":
      await fx.sql("UPDATE cash_accounts SET enabled = false WHERE id = :id", id=fx.keeper_id)
    assert (await fx.inspect())["classification"] == "contradictory"

  @pytest.mark.parametrize("problem", ["revoked", "missing-session", "no-keeper-iban", "missing-uid", "duplicate-uid", "no-route-iban"])
  async def test_reports_insufficient_evidence_rather_than_inferring_original_identities(self, fx: Fixture, problem: str) -> None:
    await fx.record()
    await fx.finish()
    if problem == "revoked":
      await fx.sql("UPDATE bank_connections SET status = 'revoked' WHERE id = :id", id=fx.connection_id)
    if problem == "missing-session":
      await fx.sql("UPDATE bank_connections SET session_id = null WHERE id = :id", id=fx.connection_id)
    if problem == "no-keeper-iban":
      await fx.sql("UPDATE cash_accounts SET iban = null WHERE id = :id", id=fx.keeper_id)
    if problem == "missing-uid":
      await fx.sql("UPDATE bank_connections SET accounts_data = '[]' WHERE id = :id", id=fx.connection_id)
    if problem == "duplicate-uid":
      await fx.sql("UPDATE bank_connections SET accounts_data = accounts_data || accounts_data WHERE id = :id", id=fx.connection_id)
    if problem == "no-route-iban":
      await fx.sql("UPDATE bank_connections SET accounts_data = jsonb_set(accounts_data, '{0,iban}', 'null') WHERE id = :id", id=fx.connection_id)
    assert (await fx.inspect())["classification"] == "insufficient-evidence"

  @pytest.mark.parametrize("problem", ["missing-fields", "invalid-uuid", "retired-scalar", "unknown-outcome", "negative-count", "duplicate-row"])
  async def test_returns_an_insufficient_report_for_historical_metadata(self, fx: Fixture, problem: str) -> None:
    planned = fx.intent()
    if problem == "invalid-uuid":
      planned["keeper"]["id"] = "not-a-uuid"
    if problem == "unknown-outcome":
      planned["retired"][0]["outcome"] = "unknown"
    if problem == "negative-count":
      planned["retired"][0]["movable"] = -1
    if problem == "duplicate-row":
      planned["retired"].append(copy.deepcopy(planned["retired"][0]))
    payload = {"phase": "started"} if problem == "missing-fields" else {**planned, "retired": {}} if problem == "retired-scalar" else planned
    await fx.record(payload)
    assert (await fx.inspect())["classification"] == "insufficient-evidence"

  async def test_redacts_physical_identifiers_provider_uids_sessions_and_transaction_descriptions(self, fx: Fixture) -> None:
    await fx.record()
    serialized = json.dumps(await fx.inspect())
    for secret in (IBAN, UID, SESSION, "Private description"):
      assert secret not in serialized
    await fx.sql(
      "UPDATE bank_connections SET accounts_data = jsonb_set(accounts_data, '{0,ledger_account}', to_jsonb(CAST(:iban AS text))) WHERE id = :id",
      id=fx.connection_id,
      iban=IBAN,
    )
    assert IBAN not in json.dumps(await fx.inspect())

  async def test_reports_unfinished_retirement_when_dependencies_or_movable_rows_remain_on_a_released_row(self, fx: Fixture) -> None:
    await fx.record()
    await fx.sql("UPDATE cash_accounts SET bank_connection_id = null, external_uid = null, invoice_payee = true WHERE id = :id", id=fx.twin_id)
    await fx.sql("UPDATE cash_accounts SET bank_connection_id = :conn, external_uid = :uid WHERE id = :id", id=fx.keeper_id, conn=fx.connection_id, uid=UID)
    await fx.sql("""UPDATE bank_connections SET accounts_data = jsonb_set(accounts_data, '{0,ledger_account}', '"1930"') WHERE id = :id""", id=fx.connection_id)
    assert _subset(
      await fx.inspect(), {"classification": "partial", "retired": [{"id": str(fx.twin_id), "currentMovable": 1, "dependencies": ["invoice-configuration"]}]}
    )

  async def test_counts_more_than_a_postgrest_page_of_remaining_transactions(self, fx: Fixture) -> None:
    await fx.record()
    await fx.sql(
      """
      INSERT INTO transactions (company_id, user_id, date, amount, currency, description, cash_account_id)
      SELECT :c, :u, '2026-06-01', -1, 'SEK', 'PG historical bulk', :cash FROM generate_series(1, 1001)
      """,
      c=fx.owner.company_id,
      u=fx.owner.user_id,
      cash=fx.twin_id,
    )
    assert (await fx.inspect())["retired"][0]["currentMovable"] == 1002

  @pytest.mark.needs_stub("api.bookkeeping.service.commit_journal_entry")
  async def test_recognizes_current_posted_origins_as_staying_even_before_their_later_link(self, fx: Fixture) -> None:
    await fx.record()
    entry_id = uuid4()
    await fx.sql(
      """
      INSERT INTO journal_entries (id, company_id, user_id, fiscal_period_id, entry_date, description, status, source_type, source_id,
                                   voucher_number, bank_booking_context)
      VALUES (:id, :c, :u, :fp, '2026-06-01', 'PG historical origin', 'draft', 'bank_transaction', :tx, 0, CAST(:context AS jsonb))
      """,
      id=entry_id,
      c=fx.owner.company_id,
      u=fx.owner.user_id,
      fp=fx.owner.fiscal_period_id,
      tx=fx.transaction_id,
      context=json.dumps(
        [
          {
            "transaction_id": str(fx.transaction_id),
            "cash_account_id": str(fx.twin_id),
            "settlement_account": "1931",
            "date": "2026-06-01",
            "amount": -100,
            "currency": "SEK",
          }
        ]
      ),
    )
    await fx.sql(
      "INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount) VALUES (:id, '1931', 0, 100), (:id, '2999', 100, 0)",
      id=entry_id,
    )
    await commit_journal_entry(fx.session, fx.owner.company_id, entry_id)
    assert _subset((await fx.inspect())["retired"][0], {"currentMovable": 0, "currentStaying": 1})

  async def test_excludes_paired_completions_from_the_inventory_but_allows_explicit_current_inspection(self, fx: Fixture) -> None:
    await fx.record()
    await fx.finish()
    completed = uuid4()
    await fx.record({"phase": "completed", "keeper": fx.intent()["keeper"], "plan_fingerprint": fx.intent()["plan_fingerprint"]}, completed, fx.started_id)
    assert await fx.inventory() == []
    assert _subset(
      (await fx.inventory(fx.owner.company_id, fx.started_id))[0],
      {"classification": "consistent-with-completion", "completionRecords": [{"eventId": str(completed)}]},
    )

  async def test_does_not_let_an_unrelated_or_foreign_company_completion_hide_a_started_event(self, fx: Fixture) -> None:
    await fx.record()
    await fx.record({"phase": "completed"}, uuid4())
    other = await seed_company(fx.session)
    await fx.record({"phase": "completed"}, uuid4(), fx.started_id, other.company_id)
    assert len(await fx.inventory()) == 1

  async def test_allows_service_inspection_while_enforcing_explicit_company_scope(self, fx: Fixture) -> None:
    await fx.record()
    assert len(await fx.inventory()) == 1
    with pytest.raises(Exception) as raised:
      await fx.inspect(uuid4())
    assert getattr(raised.value, "sqlstate", None) == "P0002"

  async def test_requires_company_scope_for_a_specific_event_even_through_the_service_role(self, fx: Fixture) -> None:
    await fx.record()
    with pytest.raises(Exception) as raised:
      await fx.inventory(None, fx.started_id)
    assert getattr(raised.value, "sqlstate", None) == "22023"

  async def test_runs_in_a_read_only_transaction_and_writes_no_verification_or_recovery_marker(self, fx: Fixture) -> None:
    await fx.record()
    await fx.finish()
    async with fx.session.begin_nested() as read_only:
      await fx.sql("SET TRANSACTION READ ONLY")
      before = await fx.state()
      assert (await fx.inspect())["classification"] == "consistent-with-completion"
      assert await fx.state() == before
      await read_only.rollback()
