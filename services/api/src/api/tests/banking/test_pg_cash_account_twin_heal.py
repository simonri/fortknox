"""Port of tests/pg/cash-account-twin-heal.pg.test.ts (27 cases; ported early by banking.api.05, its file row is
banking.tests.02's): the twin repair RPCs plan_cash_account_twins, heal_cash_account_twins and
verify_cash_account_twin_repair (api.cash_accounts.twin_repair, reached through api.cash_accounts.service as the
heal-twins wrappers reach them) and cash_repair_journal_state.

`SELECT rpc(...)` as the superuser pool is the Python RPC called with no user in the session context, the trusted
server path. Their `RAISE ... USING ERRCODE` refusals are CashAccountRpcError with the same SQLSTATE.

Under PLAN 4.1 step 4 (no anon/authenticated/service_role roles, no GRANTs): 'allows service verification and
denies anonymous and authenticated callers' keeps its service-path assertion; its two role refusals have no
counterpart. 'requires the service role for planning and execution' (EXECUTE revoked from authenticated) becomes
the Fortknox form of a server-only RPC: no API route reaches the twin repair. 'scopes verification by company even
for the service role' runs on the one server path.

The three races need transactions that really commit on two connections, so they run on a scratch database of this
module's own (api.tests.fixtures.scratch). 'reads one consistent snapshot for a dry-run statement' was two plan calls
in one SQL statement; a Python plan is no SQL function, so the case asserts what made the snapshot consistent: the
plan reads everything it decides on in one statement, while a writer that commits meanwhile changes the next plan's
fingerprint (DECISIONS 2026-11-19).
"""

import ast
import asyncio
import importlib.util
import json
import os
import re
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.app import app as api_app
from api.bookkeeping.service import commit_journal_entry
from api.cash_accounts import service as cash_accounts_service
from api.cash_accounts.manage import CashAccountRpcError
from api.cash_accounts.twin_repair import check_cash_twin_expected_state
from api.common.db.postgres import create_async_engine
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry, refused, scalar, seed_company
from api.tests.fixtures.scratch import scratch_database
from fastapi.routing import APIRoute
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio

IBAN = "SE0000000000000000000001"
ACTOR = {"type": "system", "label": "pg twin repair"}
HEX64 = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True, slots=True)
class World:
  session: AsyncSession
  owner: Seeded
  connection_id: str
  keeper_id: str
  twin_id: str
  operation_id: str

  async def sql(self, statement: str, **params: Any) -> None:
    await self.session.execute(text(statement), params)

  async def rows(self, statement: str, **params: Any) -> list[dict[str, Any]]:
    return [dict(r) for r in (await self.session.execute(text(statement), params)).mappings().all()]

  async def plan(self) -> dict[str, Any]:
    return await cash_accounts_service.plan_cash_account_twins(self.session, self.owner.company_id)

  async def heal(self, fingerprint: str, operation_id: str | None = None, actor: dict[str, Any] | None = None) -> dict[str, Any]:
    return await cash_accounts_service.heal_cash_account_twins(
      self.session, self.owner.company_id, fingerprint, operation_id or self.operation_id, actor or ACTOR
    )

  async def verify(self, operation_id: str | None = None, company_id: UUID | str | None = None) -> dict[str, Any]:
    return await cash_accounts_service.verify_cash_account_twin_repair(self.session, company_id or self.owner.company_id, operation_id or self.operation_id)

  async def transaction(self, transaction_id: str | None = None) -> str:
    tx = transaction_id or str(uuid4())
    await self.sql(
      """INSERT INTO transactions(id, company_id, user_id, date, amount, currency, description, cash_account_id)
         VALUES (:id, :c, :u, '2026-01-02', -25, 'SEK', 'PG twin fixture', :ca)""",
      id=tx,
      c=self.owner.company_id,
      u=self.owner.user_id,
      ca=self.twin_id,
    )
    return tx

  async def receipt_ids(self) -> list[dict[str, Any]]:
    return await self.rows("SELECT event_id FROM processing_history WHERE event_id = :op", op=self.operation_id)

  async def cash_count(self) -> int:
    return int(await scalar(self.session, "SELECT count(*) FROM cash_accounts WHERE company_id = :c", c=self.owner.company_id))


async def set_up(session: AsyncSession, owner: Seeded | None = None) -> World:
  owner = owner or await seed_company(session)
  w = World(session, owner, str(uuid4()), str(uuid4()), str(uuid4()), str(uuid4()))
  await w.sql(
    """INSERT INTO bank_connections(id, company_id, user_id, session_id, status, accounts_data)
       VALUES (:id, :c, :u, 'pg-heal-session', 'active', CAST(:a AS jsonb))""",
    id=w.connection_id,
    c=owner.company_id,
    u=owner.user_id,
    a=json.dumps([{"uid": "live-uid", "currency": "SEK", "iban": IBAN, "ledger_account": "1931", "enabled": True}]),
  )
  await w.sql(
    """INSERT INTO cash_accounts(id, company_id, ledger_account, currency, iban, source, created_at)
       VALUES (:id, :c, '1930', 'SEK', :iban, 'manual', '2026-01-01')""",
    id=w.keeper_id,
    c=owner.company_id,
    iban=IBAN,
  )
  await w.sql(
    """INSERT INTO cash_accounts(id, company_id, ledger_account, currency, iban, bank_connection_id, external_uid, created_at)
       VALUES (:id, :c, '1931', 'SEK', :iban, :b, 'live-uid', '2026-02-01')""",
    id=w.twin_id,
    c=owner.company_id,
    iban=IBAN,
    b=w.connection_id,
  )
  return w


@pytest_asyncio.fixture
async def w(session: AsyncSession) -> World:
  return await set_up(session)


async def rpc_refusal(call: Any) -> CashAccountRpcError:
  with pytest.raises(CashAccountRpcError) as caught:
    await call
  return caught.value


def subset(actual: Any, expected: Any) -> bool:
  """toMatchObject: every expected key (recursively) equals the actual's; lists match element-wise and in length."""
  if isinstance(expected, dict):
    return isinstance(actual, dict) and all(k in actual and subset(actual[k], v) for k, v in expected.items())
  if isinstance(expected, list):
    return isinstance(actual, list) and len(actual) == len(expected) and all(subset(a, e) for a, e in zip(actual, expected, strict=True))
  return actual == expected


REPAIR_MODULES = frozenset({"api.cash_accounts.twin_repair", "api.cash_accounts.heal_twins"})
REPAIR_DELEGATES = frozenset({"plan_cash_account_twins", "heal_cash_account_twins", "verify_cash_account_twin_repair"})
_REPAIR_NAMES = REPAIR_DELEGATES | {m.rsplit(".", 1)[1] for m in REPAIR_MODULES}


def app_import_graph() -> set[str]:
  """Every api module a fresh interpreter has loaded after `import api.app` (the app with all its routers)."""
  code = "import json, sys; import api.app; print(json.dumps(sorted(m for m in sys.modules if m == 'api' or m.startswith('api.'))))"
  done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, env=os.environ.copy())
  return set(json.loads(done.stdout.strip().splitlines()[-1]))


def repair_references(module: str) -> Iterator[tuple[str, str]]:
  """(enclosing function or '<module>', reference) for every import of a repair module and every use of a repair
  module's or delegate's name in `module`'s source."""
  spec = importlib.util.find_spec(module)
  if spec is None or spec.origin is None or not spec.origin.endswith(".py"):
    return

  def walk(node: ast.AST, where: str) -> Iterator[tuple[str, str]]:
    for child in ast.iter_child_nodes(node):
      inner = child.name if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef) else where
      if isinstance(child, ast.Import):
        yield from ((where, a.name) for a in child.names if a.name in REPAIR_MODULES)
      elif isinstance(child, ast.ImportFrom):
        yield from ((where, f"{child.module}.{a.name}") for a in child.names if child.module in REPAIR_MODULES or f"{child.module}.{a.name}" in REPAIR_MODULES)
      elif isinstance(child, ast.Name) and child.id in _REPAIR_NAMES:
        yield where, child.id
      elif isinstance(child, ast.Attribute) and child.attr in _REPAIR_NAMES:
        yield where, child.attr
      yield from walk(child, inner)

  yield from walk(ast.parse(Path(spec.origin).read_text()), "<module>")


class TestCompanyTwinPlanAndAtomicReceipt:
  async def test_applies_every_eligible_physical_group_in_the_company_approval(self, w: World) -> None:
    second_iban = "SE0000000000000000000002"
    second_keeper, second_twin = str(uuid4()), str(uuid4())
    await w.sql(
      """INSERT INTO cash_accounts(id, company_id, ledger_account, currency, iban, source, created_at)
         VALUES (:id, :c, '1932', 'SEK', :iban, 'manual', '2026-01-01')""",
      id=second_keeper,
      c=w.owner.company_id,
      iban=second_iban,
    )
    await w.sql(
      """INSERT INTO cash_accounts(id, company_id, ledger_account, currency, iban, bank_connection_id, external_uid, created_at)
         VALUES (:id, :c, '1933', 'SEK', :iban, :b, 'second-uid', '2026-02-01')""",
      id=second_twin,
      c=w.owner.company_id,
      iban=second_iban,
      b=w.connection_id,
    )
    await w.sql(
      "UPDATE bank_connections SET accounts_data = accounts_data || CAST(:a AS jsonb) WHERE id = :id",
      id=w.connection_id,
      a=json.dumps([{"uid": "second-uid", "iban": second_iban, "currency": "SEK", "ledger_account": "1933", "enabled": True}]),
    )
    reviewed = await w.plan()
    assert len(reviewed["groups"]) == 2
    receipt = await w.heal(reviewed["fingerprint"])
    assert len(receipt["groups"]) == 2
    assert (await w.plan())["groups"] == []
    ids = await w.rows("SELECT id::text AS id FROM cash_accounts WHERE company_id = :c ORDER BY ledger_account", c=w.owner.company_id)
    assert ids == [{"id": w.keeper_id}, {"id": second_keeper}]

  async def test_selects_the_oldest_stable_keeper_and_describes_the_exact_move(self, w: World) -> None:
    await w.transaction()
    result = await w.plan()
    assert HEX64.match(result["fingerprint"])
    assert len(result["groups"]) == 1
    assert subset(
      result["groups"][0],
      {
        "keeper": {"id": w.keeper_id, "ledger_account": "1930"},
        "skipped": None,
        "liveRowId": w.twin_id,
        "accountsDataLedgerFrom": "1931",
      },
    )
    assert result["groups"][0]["keeper"] == {"id": w.keeper_id, "ledger_account": "1930"}
    assert len(result["groups"][0]["retired"]) == 1
    assert subset(result["groups"][0]["retired"][0], {"id": w.twin_id, "movable": 1, "staying": 0, "outcome": "deleted"})

  async def test_commits_one_immutable_receipt_and_returns_it_after_twins_disappear_including_a_lost_response_retry(self, w: World) -> None:
    tx = await w.transaction()
    reviewed = await w.plan()
    result = await w.heal(reviewed["fingerprint"])
    assert subset(result, {"operationId": w.operation_id, "companyId": str(w.owner.company_id), "fingerprint": reviewed["fingerprint"], "dryRun": False})
    assert IBAN not in json.dumps(result)
    assert (await w.plan())["groups"] == []
    assert await w.heal(reviewed["fingerprint"]) == result
    assert await scalar(w.session, "SELECT cash_account_id::text FROM transactions WHERE id = :id", id=tx) == w.keeper_id
    receipts = await w.rows("SELECT payload FROM processing_history WHERE event_id = :op", op=w.operation_id)
    assert len(receipts) == 1
    payload = receipts[0]["payload"]
    assert set(payload) == {"phase", "plan_fingerprint", "result", "verification"}
    assert payload["phase"] == "completed"
    assert payload["plan_fingerprint"] == reviewed["fingerprint"]
    assert payload["result"] == result
    verification = payload["verification"]
    assert set(verification) == {"schemaVersion", "cashAccounts", "journals", "transactions"}
    assert verification["schemaVersion"] == 1
    assert isinstance(verification["cashAccounts"], list)
    assert verification["journals"] == []
    assert len(verification["transactions"]) == 1
    assert set(verification["transactions"][0]) == {"id", "cashAccountId", "hash"}
    assert verification["transactions"][0]["id"] == tx
    assert verification["transactions"][0]["cashAccountId"] == w.keeper_id
    assert HEX64.match(verification["transactions"][0]["hash"])
    async with refused(w.session):
      await w.sql("UPDATE processing_history SET payload = '{}' WHERE event_id = :op", op=w.operation_id)

  async def test_rolls_back_the_whole_repair_and_its_receipt_when_the_caller_transaction_aborts(self, w: World) -> None:
    await w.transaction()
    reviewed = await w.plan()
    savepoint = await w.session.begin_nested()
    await w.heal(reviewed["fingerprint"])
    with pytest.raises(DBAPIError) as caught:
      await w.sql("SELECT 1 / 0")
    assert getattr(caught.value.orig.__cause__, "sqlstate", None) == "22012"  # type: ignore[union-attr]
    await savepoint.rollback()
    assert await w.plan() == reviewed
    assert await w.receipt_ids() == []
    assert subset(await w.heal(reviewed["fingerprint"]), {"operationId": w.operation_id})

  async def test_rejects_a_changed_review_before_any_mutation(self, w: World) -> None:
    reviewed = await w.plan()
    await w.transaction()
    refusal = await rpc_refusal(w.heal(reviewed["fingerprint"]))
    assert refusal.code == "PT409"
    assert await w.cash_count() == 2
    assert await w.receipt_ids() == []

  async def test_rejects_reuse_of_an_operation_id_for_a_different_fingerprint(self, w: World) -> None:
    reviewed = await w.plan()
    await w.heal(reviewed["fingerprint"])
    refusal = await rpc_refusal(w.heal("f" * 64))
    assert (refusal.code, str(refusal)) == ("23505", "CASH_ACCOUNT_OPERATION_ID_CONFLICT")

  # 20261016130000: the actor list follows ProcessingHistoryActorType.
  async def test_records_a_service_accounts_key_as_the_receipts_actor_and_still_refuses_a_type_outside_the_vocabulary(self, w: World) -> None:
    reviewed = await w.plan()
    service_account_actor = {"type": "service_account", "id": str(uuid4()), "label": "Nattlig synk"}
    refusal = await rpc_refusal(w.heal(reviewed["fingerprint"], actor={"type": "robot", "label": "x"}))
    assert (refusal.code, str(refusal)) == ("22023", "CASH_ACCOUNT_HEAL_INVALID_INPUT")
    result = await w.heal(reviewed["fingerprint"], actor=service_account_actor)
    assert subset(result, {"operationId": w.operation_id, "dryRun": False})
    assert await w.rows("SELECT actor FROM processing_history WHERE event_id = :op", op=w.operation_id) == [{"actor": service_account_actor}]

  async def test_verifies_current_bindings_after_the_final_twin_disappears_and_excludes_bank_details_from_the_receipt(self, w: World) -> None:
    await w.transaction()
    await w.heal((await w.plan())["fingerprint"])
    assert (await w.plan())["groups"] == []
    assert subset(
      await w.verify(), {"status": "consistent", "cashAccountsChecked": 2, "transactionsChecked": 1, "journalsChecked": 0, "issues": [], "routingIssues": []}
    )
    payload = await scalar(w.session, "SELECT payload FROM processing_history WHERE event_id = :op", op=w.operation_id)
    assert IBAN not in json.dumps(payload)
    assert "PG twin fixture" not in json.dumps(payload)
    await w.sql(
      """UPDATE cash_accounts SET balance = 123, balance_updated_at = now(),
      balance_reference = jsonb_build_object('date', '2026-01-01', 'type', 'closingBooked', 'fetched_at', now()) WHERE id = :id""",
      id=w.keeper_id,
    )
    assert (await w.verify())["status"] == "consistent"

  async def test_detects_a_later_wrong_route_even_with_no_twins_remaining(self, w: World) -> None:
    await w.heal((await w.plan())["fingerprint"])
    await w.sql("""UPDATE bank_connections SET accounts_data = jsonb_set(accounts_data, '{0,ledger_account}', '"1939"') WHERE id = :id""", id=w.connection_id)
    assert (await w.plan())["groups"] == []
    assert subset(
      await w.verify(),
      {"status": "changed", "issues": [], "routingIssues": [{"kind": "ledger-mismatch", "connectionId": w.connection_id, "cashAccountId": w.keeper_id}]},
    )

  async def test_detects_a_live_cash_account_removed_from_the_connection_selection(self, w: World) -> None:
    await w.heal((await w.plan())["fingerprint"])
    await w.sql("UPDATE bank_connections SET accounts_data = '[]' WHERE id = :id", id=w.connection_id)
    assert subset(
      await w.verify(),
      {"status": "changed", "routingIssues": [{"kind": "cash-account-not-selected", "connectionId": w.connection_id, "cashAccountId": w.keeper_id}]},
    )

  async def test_detects_a_repaired_keeper_left_on_a_revoked_connection(self, w: World) -> None:
    await w.heal((await w.plan())["fingerprint"])
    await w.sql("UPDATE bank_connections SET status = 'revoked' WHERE id = :id", id=w.connection_id)
    assert subset(
      await w.verify(),
      {"status": "changed", "routingIssues": [{"kind": "inactive-connection", "connectionId": w.connection_id, "cashAccountId": w.keeper_id}]},
    )

  async def test_allows_service_verification(self, w: World) -> None:
    # The anon and authenticated refusals were EXECUTE grants; Fortknox has no such roles (PLAN 4.1 step 4).
    await w.heal((await w.plan())["fingerprint"])
    assert (await w.verify())["status"] == "consistent"

  async def test_detects_a_lost_binding_instead_of_treating_zero_twin_groups_as_success(self, w: World) -> None:
    tx = await w.transaction()
    await w.heal((await w.plan())["fingerprint"])
    await w.sql("UPDATE transactions SET cash_account_id = null WHERE id = :id", id=tx)
    assert (await w.plan())["groups"] == []
    assert subset(
      await w.verify(),
      {
        "status": "changed",
        "issues": [{"kind": "transaction-or-anchor-changed", "id": tx, "expectedCashAccountId": w.keeper_id, "currentCashAccountId": None}],
      },
    )

  async def test_reports_insufficient_evidence_for_historical_events_rather_than_inventing_proof(self, w: World) -> None:
    await w.sql(
      """INSERT INTO processing_history(event_id, company_id, correlation_id, aggregate_type, aggregate_id,
           event_type, payload, actor, occurred_at) VALUES (:op, :c, :op, 'System', :c, 'CashAccountTwinsMerged',
           '{"phase":"started"}', CAST(:a AS jsonb), now())""",
      op=w.operation_id,
      c=w.owner.company_id,
      a=json.dumps(ACTOR),
    )
    assert subset(await w.verify(), {"status": "insufficient-evidence", "receiptPhase": "started"})

  async def test_scopes_verification_by_company_even_for_the_service_role(self, w: World) -> None:
    await w.heal((await w.plan())["fingerprint"])
    refusal = await rpc_refusal(w.verify(w.operation_id, uuid4()))
    assert refusal.code == "P0002"

  async def test_captures_and_verifies_transaction_bindings_beyond_the_rest_page_limit(self, w: World) -> None:
    await w.sql(
      """INSERT INTO transactions(company_id, user_id, date, amount, currency, description, cash_account_id)
         SELECT :c, :u, '2026-01-02', -25, 'SEK', 'PG large repair', :ca FROM generate_series(1, 1101)""",
      c=w.owner.company_id,
      u=w.owner.user_id,
      ca=w.twin_id,
    )
    late_id = await scalar(w.session, "SELECT id::text FROM transactions WHERE company_id = :c ORDER BY id OFFSET 1000 LIMIT 1", c=w.owner.company_id)
    await w.heal((await w.plan())["fingerprint"])
    assert subset(await w.verify(), {"status": "consistent", "transactionsChecked": 1101})
    await w.sql("UPDATE transactions SET cash_account_id = null WHERE id = :id", id=late_id)
    assert subset(await w.verify(), {"status": "changed", "issues": [{"kind": "transaction-or-anchor-changed", "id": late_id}]})

  async def test_proves_that_an_existing_posted_voucher_and_its_anchored_transaction_were_preserved(self, w: World) -> None:
    historical = await seed_company(w.session)
    voucher = await insert_posted_journal_entry(
      w.session, historical, voucher_number=1, entry_date=date(2026, 1, 2), lines=[Line("1931", 25, 0), Line("2999", 0, 25)]
    )
    connection, keeper, manual = str(uuid4()), str(uuid4()), str(uuid4())
    await w.sql(
      """INSERT INTO bank_connections(id, company_id, user_id, session_id, status, accounts_data)
         VALUES (:id, :c, :u, 'pg-voucher-proof', 'active', CAST(:a AS jsonb))""",
      id=connection,
      c=historical.company_id,
      u=historical.user_id,
      a=json.dumps([{"uid": "voucher-proof-uid", "currency": "SEK", "iban": IBAN, "ledger_account": "1931", "enabled": True}]),
    )
    await w.sql(
      """INSERT INTO cash_accounts(id, company_id, ledger_account, currency, iban, bank_connection_id, external_uid)
         VALUES (:id, :c, '1931', 'SEK', :iban, :b, 'voucher-proof-uid')""",
      id=keeper,
      c=historical.company_id,
      iban=IBAN,
      b=connection,
    )
    await w.sql(
      """INSERT INTO cash_accounts(id, company_id, ledger_account, currency, iban, source, is_primary)
         VALUES (:id, :c, '1930', 'SEK', :iban, 'manual', true)""",
      id=manual,
      c=historical.company_id,
      iban=IBAN,
    )
    await w.sql(
      """INSERT INTO transactions(company_id, user_id, date, amount, currency, description, cash_account_id, journal_entry_id)
         VALUES (:c, :u, '2026-01-02', 25, 'SEK', 'PG anchored', :k, :v),
           (:c, :u, '2026-01-02', 25, 'SEK', 'PG movable', :m, null)""",
      c=historical.company_id,
      u=historical.user_id,
      k=keeper,
      v=voucher,
      m=manual,
    )
    before = await _journal_state(w.session, historical.company_id, voucher)
    reviewed = await cash_accounts_service.plan_cash_account_twins(w.session, historical.company_id)
    op = str(uuid4())
    await cash_accounts_service.heal_cash_account_twins(w.session, historical.company_id, reviewed["fingerprint"], op, ACTOR)
    assert subset(await w.verify(op, historical.company_id), {"status": "consistent", "journalsChecked": 1, "transactionsChecked": 2})
    assert await _journal_state(w.session, historical.company_id, voucher) == before

  async def test_fingerprints_transaction_identities_not_just_their_count(self, w: World) -> None:
    tx = await w.transaction()
    before = await w.plan()
    await w.sql("DELETE FROM transactions WHERE id = :id", id=tx)
    await w.transaction()
    assert (await w.plan())["fingerprint"] != before["fingerprint"]

  @pytest.mark.parametrize("change", ["session", "enabled", "primary", "routing", "invoice-configuration", "reference"])
  async def test_fingerprints_changes_to(self, w: World, change: str) -> None:
    before = await w.plan()
    if change == "session":
      await w.sql("UPDATE bank_connections SET session_id = 'replacement' WHERE id = :id", id=w.connection_id)
    if change == "enabled":
      await w.sql("UPDATE cash_accounts SET enabled = false WHERE id = :id", id=w.twin_id)
    if change == "primary":
      await w.sql("UPDATE cash_accounts SET is_primary = true WHERE id = :id", id=w.twin_id)
    if change == "routing":
      await w.sql("""UPDATE bank_connections SET accounts_data = jsonb_set(accounts_data, '{0,ledger_account}', '"1930"') WHERE id = :id""", id=w.connection_id)
    if change == "invoice-configuration":
      await w.sql("UPDATE cash_accounts SET bankgiro = '123-4567' WHERE id = :id", id=w.twin_id)
    if change == "reference":
      await w.sql(
        "INSERT INTO account_reconciliations(company_id, account_key, through_date, signed_by) VALUES (:c, :k, '2026-01-02', :u)",
        c=w.owner.company_id,
        k=f"bank:{w.twin_id}",
        u=w.owner.user_id,
      )
    assert (await w.plan())["fingerprint"] != before["fingerprint"]

  async def test_ignores_balance_only_observations_and_sync_timestamps_in_the_fingerprint(self, w: World) -> None:
    before = await w.plan()
    await w.sql(
      """UPDATE cash_accounts SET balance = 123, available_balance = 120, balance_updated_at = now(),
      balance_reference = jsonb_build_object('date', '2026-01-01', 'type', 'closingBooked', 'fetched_at', now()) WHERE id = :id""",
      id=w.twin_id,
    )
    await w.sql(
      "UPDATE bank_connections SET last_synced_at = now(), accounts_data = jsonb_set(accounts_data, '{0,balance}', '123') WHERE id = :id", id=w.connection_id
    )
    assert (await w.plan())["fingerprint"] == before["fingerprint"]

  async def test_gives_primary_priority_over_age_when_there_is_no_posted_history(self, w: World) -> None:
    await w.sql("UPDATE cash_accounts SET is_primary = true WHERE id = :id", id=w.twin_id)
    assert subset((await w.plan())["groups"][0], {"keeper": {"id": w.twin_id}, "skipped": "already-merged"})

  async def test_reports_invoice_dependencies_before_execution(self, w: World) -> None:
    await w.sql("UPDATE cash_accounts SET bankgiro = '123-4567' WHERE id = :id", id=w.twin_id)
    group = (await w.plan())["groups"][0]
    assert group["skipped"] == "retirement-dependencies"
    assert len(group["retired"]) == 1
    assert group["retired"][0]["dependencies"] == ["invoice-configuration"]

  @pytest.mark.parametrize("reason", ["no-live-row", "several-live-rows", "routing-outside-group", "identity-mismatch"])
  async def test_refuses_an_ambiguous_group(self, w: World, reason: str) -> None:
    if reason == "no-live-row":
      await w.sql("UPDATE bank_connections SET status = 'revoked' WHERE id = :id", id=w.connection_id)
    if reason == "several-live-rows":
      await w.sql("UPDATE cash_accounts SET bank_connection_id = :b, external_uid = 'second-live' WHERE id = :id", b=w.connection_id, id=w.keeper_id)
      await w.sql(
        """UPDATE bank_connections SET accounts_data = accounts_data || '[{"uid":"second-live","currency":"SEK"}]' WHERE id = :id""", id=w.connection_id
      )
    if reason == "routing-outside-group":
      await w.sql("""UPDATE bank_connections SET accounts_data = jsonb_set(accounts_data, '{0,ledger_account}', '"1939"') WHERE id = :id""", id=w.connection_id)
    if reason == "identity-mismatch":
      await w.sql("""UPDATE bank_connections SET accounts_data = jsonb_set(accounts_data, '{0,iban}', '"OTHER"') WHERE id = :id""", id=w.connection_id)
    assert (await w.plan())["groups"][0]["skipped"] == reason

  async def test_keeps_planning_and_execution_server_only(self, w: World) -> None:
    # 'requires the service role for planning and execution': EXECUTE was revoked from authenticated. Without
    # roles (PLAN 4.1 step 4) the API is the only database client, and no route of it reaches the twin repair; the
    # repair runs from the operator command (banking.script.01) as the trusted server path. The proof is the app's
    # import graph: neither repair module is loaded by importing the app, and no loaded module names them or calls
    # the three delegates api.cash_accounts.service holds for them.
    loaded = app_import_graph()
    assert REPAIR_MODULES.isdisjoint(loaded)
    for name in sorted(loaded):
      for where, ref in repair_references(name):
        assert name == "api.cash_accounts.service" and where in REPAIR_DELEGATES, f"{name} reaches the twin repair ({ref} in {where})"
    assert not any("twin" in route.path for route in api_app.routes if isinstance(route, APIRoute))
    assert HEX64.match((await w.plan())["fingerprint"])

  async def test_uses_posted_history_before_primary_and_skips_split_history(self, w: World) -> None:
    historical = await seed_company(w.session)
    await insert_posted_journal_entry(w.session, historical, voucher_number=900, entry_date=date(2026, 1, 2), lines=[Line("1930", 25, 0), Line("2999", 0, 25)])
    await w.sql(
      """INSERT INTO cash_accounts(company_id, ledger_account, currency, iban, is_primary)
         VALUES (:c, '1930', 'SEK', :iban, false), (:c, '1931', 'SEK', :iban, true)""",
      c=historical.company_id,
      iban=IBAN,
    )
    report = await cash_accounts_service.plan_cash_account_twins(w.session, historical.company_id)
    assert report["groups"][0]["keeper"]["ledger_account"] == "1930"
    second = str(uuid4())
    await w.sql(
      """INSERT INTO journal_entries(id, company_id, user_id, fiscal_period_id, entry_date, description, source_type, status, voucher_number)
         VALUES (:id, :c, :u, :fp, '2026-01-02', 'PG split history', 'manual', 'draft', 0)""",
      id=second,
      c=historical.company_id,
      u=historical.user_id,
      fp=historical.fiscal_period_id,
    )
    await w.sql(
      "INSERT INTO journal_entry_lines(journal_entry_id, account_number, debit_amount, credit_amount) VALUES (:id, '1931', 25, 0), (:id, '2999', 0, 25)",
      id=second,
    )
    await commit_journal_entry(w.session, historical.company_id, second)
    report = await cash_accounts_service.plan_cash_account_twins(w.session, historical.company_id)
    assert subset(report["groups"][0], {"keeper": None, "skipped": "split-ledgers", "postedLedgers": ["1930", "1931"]})


async def _journal_state(session: AsyncSession, company_id: UUID, entry_id: UUID) -> Any:
  from api.cash_accounts.twin_repair import cash_repair_journal_state

  return await cash_repair_journal_state(session, company_id, entry_id)


# ── Races: two connections that really commit ─────────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "cash_account_twin_heal") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  engine = create_async_engine(dsn=scratch_url, application_name="test_cash_account_twin_heal", pool_size=4, pool_recycle=-1)
  try:
    yield engine
  finally:
    await engine.dispose()


async def committed_world(engine: AsyncEngine) -> World:
  async with AsyncSession(engine, expire_on_commit=False) as seed:
    world = await set_up(seed)
    await seed.commit()
  return world


async def backend_pid(session: AsyncSession) -> int:
  return int((await session.execute(text("SELECT pg_backend_pid()"))).scalar_one())


async def wait_blocked(engine: AsyncEngine, pid: int) -> None:
  async with AsyncSession(engine) as probe:
    for _ in range(250):
      blocked = (await probe.execute(text("SELECT cardinality(pg_blocking_pids(:p)) > 0"), {"p": pid})).scalar_one()
      await probe.rollback()
      if blocked:
        return
      await asyncio.sleep(0.02)
  raise AssertionError("Expected the heal to block on the company lock")


class TestRaces:
  async def test_serializes_concurrent_retries_into_one_receipt(self, scratch_engine: AsyncEngine) -> None:
    base = await committed_world(scratch_engine)
    async with AsyncSession(scratch_engine, expire_on_commit=False) as client, AsyncSession(scratch_engine, expire_on_commit=False) as other:
      w = replace(base, session=client)
      reviewed = await w.plan()
      result = await w.heal(reviewed["fingerprint"])
      await other.execute(text("SET LOCAL statement_timeout = '8s'"))
      pid = await backend_pid(other)
      pending = asyncio.create_task(replace(base, session=other).heal(reviewed["fingerprint"]))
      await wait_blocked(scratch_engine, pid)
      await client.commit()
      assert await pending == result
      await other.commit()
      assert await scalar(client, "SELECT count(*) FROM processing_history WHERE event_id = :op", op=base.operation_id) == 1

  async def test_reads_one_consistent_snapshot_for_a_dry_run_while_another_writer_changes_routing(self, scratch_engine: AsyncEngine) -> None:
    base = await committed_world(scratch_engine)
    statements: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
      statements.append(statement)

    async with AsyncSession(scratch_engine, expire_on_commit=False) as client, AsyncSession(scratch_engine, expire_on_commit=False) as writer:
      w = replace(base, session=client)
      await scalar(client, "SELECT 1")
      event.listen(scratch_engine.sync_engine, "before_cursor_execute", record)
      try:
        before = await w.plan()
      finally:
        event.remove(scratch_engine.sync_engine, "before_cursor_execute", record)
      # Everything the dry run decides on is read by one statement, so it sees one snapshot.
      assert len(statements) == 1
      await writer.execute(text("UPDATE cash_accounts SET enabled = false WHERE id = :id"), {"id": base.twin_id})
      await writer.commit()
      assert (await w.plan())["fingerprint"] != before["fingerprint"]
      await client.rollback()

  async def test_rechecks_the_current_plan_after_waiting_for_a_competing_company_mutation(self, scratch_engine: AsyncEngine) -> None:
    base = await committed_world(scratch_engine)
    async with AsyncSession(scratch_engine, expire_on_commit=False) as client, AsyncSession(scratch_engine, expire_on_commit=False) as other:
      reviewed = await replace(base, session=client).plan()
      await client.commit()
      await client.execute(text("SELECT id FROM companies WHERE id = :c FOR NO KEY UPDATE"), {"c": base.owner.company_id})
      await other.execute(text("SET LOCAL statement_timeout = '8s'"))
      pid = await backend_pid(other)
      pending = asyncio.create_task(replace(base, session=other).heal(reviewed["fingerprint"]))
      await wait_blocked(scratch_engine, pid)
      await client.execute(text("UPDATE cash_accounts SET enabled = false WHERE id = :id"), {"id": base.twin_id})
      await client.commit()
      refusal = await rpc_refusal(pending)
      assert refusal.code == "PT409"
      await other.rollback()
      assert await scalar(client, "SELECT count(*) FROM cash_accounts WHERE company_id = :c", c=base.owner.company_id) == 2
      assert await scalar(client, "SELECT count(*) FROM processing_history WHERE event_id = :op", op=base.operation_id) == 0


class TestVerifyReadsOneSnapshot:
  async def test_reads_the_receipt_hashes_and_routes_in_one_statement(self, scratch_engine: AsyncEngine) -> None:
    # Not a TS case: verify_cash_account_twin_repair was STABLE, so its receipt, check and routing reads shared one
    # snapshot. Only one statement of the Python verify reads tables; the others read or set the session's TimeZone
    # and the statement timestamp.
    base = await committed_world(scratch_engine)
    statements: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
      statements.append(statement)

    async with AsyncSession(scratch_engine, expire_on_commit=False) as client:
      w = replace(base, session=client)
      await w.transaction()
      await w.heal((await w.plan())["fingerprint"])
      event.listen(scratch_engine.sync_engine, "before_cursor_execute", record)
      try:
        verified = await w.verify()
        check = await check_cash_twin_expected_state(client, base.owner.company_id, await receipt_proof(w))
      finally:
        event.remove(scratch_engine.sync_engine, "before_cursor_execute", record)
      assert verified["status"] == "consistent"
      assert check["status"] == "consistent"
      reads = [s for s in statements if not s.lstrip().startswith(SESSION_ONLY)]
      # One for verify, one for the standalone check, one for the test's own receipt read.
      assert len(reads) == 3
      await client.rollback()


SESSION_ONLY = ("SELECT current_setting(", "SELECT set_config(", "SELECT to_jsonb(statement_timestamp())")


async def receipt_proof(w: World) -> Any:
  return await scalar(w.session, "SELECT payload->'verification' FROM processing_history WHERE event_id = :op", op=w.operation_id)


class TestSqlParity:
  """Not TS cases: where the Python port could part from the SQL functions."""

  async def test_a_connection_with_a_null_status_and_no_session_is_a_missing_session(self, w: World) -> None:
    # `NULL NOT IN ('active','error') OR false` is not true, so the function's CASE gave 'missing-session'.
    await w.heal((await w.plan())["fingerprint"])
    await w.sql("UPDATE bank_connections SET status = NULL, session_id = NULL WHERE id = :id", id=w.connection_id)
    assert subset(
      await w.verify(),
      {"status": "changed", "routingIssues": [{"kind": "missing-session", "connectionId": w.connection_id, "cashAccountId": w.keeper_id}]},
    )

  async def test_refuses_a_fingerprint_with_a_trailing_newline_as_invalid_input(self, w: World) -> None:
    reviewed = await w.plan()
    refusal = await rpc_refusal(w.heal(reviewed["fingerprint"] + "\n"))
    assert (refusal.code, str(refusal)) == ("22023", "CASH_ACCOUNT_HEAL_INVALID_INPUT")
    await w.heal(reviewed["fingerprint"])
    refusal = await rpc_refusal(w.heal(reviewed["fingerprint"] + "\n"))
    assert (refusal.code, str(refusal)) == ("22023", "CASH_ACCOUNT_HEAL_INVALID_INPUT")

  async def test_answers_canonical_ids_and_the_receipt_for_a_non_canonical_retry(self, w: World) -> None:
    upper_company, upper_operation = str(w.owner.company_id).upper(), w.operation_id.upper()
    reviewed = await cash_accounts_service.plan_cash_account_twins(w.session, upper_company)
    assert reviewed["companyId"] == str(w.owner.company_id)
    receipt = await w.heal(reviewed["fingerprint"])
    retried = await cash_accounts_service.heal_cash_account_twins(w.session, upper_company, reviewed["fingerprint"], upper_operation, ACTOR)
    assert retried == receipt
    assert (retried["companyId"], retried["operationId"]) == (str(w.owner.company_id), w.operation_id)
    verified = await w.verify(upper_operation, upper_company)
    assert (verified["companyId"], verified["operationId"], verified["status"]) == (str(w.owner.company_id), w.operation_id, "consistent")

  @pytest.mark.parametrize("call", ["plan", "heal", "verify"])
  async def test_refuses_a_malformed_id_as_invalid_uuid_text(self, w: World, call: str) -> None:
    if call == "plan":
      pending = cash_accounts_service.plan_cash_account_twins(w.session, "not-a-uuid")
    elif call == "heal":
      pending = cash_accounts_service.heal_cash_account_twins(w.session, w.owner.company_id, "f" * 64, "not-a-uuid", ACTOR)
    else:
      pending = w.verify("not-a-uuid")
    refusal = await rpc_refusal(pending)
    assert (refusal.code, str(refusal)) == ("22P02", 'invalid input syntax for type uuid: "not-a-uuid"')
