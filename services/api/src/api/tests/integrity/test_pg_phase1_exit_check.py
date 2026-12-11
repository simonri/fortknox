"""Port of tests/pg/phase1-exit-check.pg.test.ts: Phase 1 of the building-blocks plan, as one pg-real walk.

"Every new posting has an actor and a receipt; a harness on a service account sees the capabilities, stages an attest
over REST and receives the decision as an event that survives a crash."

1. the owner, with a key of their own, creates a service account (POST /service-accounts) and mints its key
   (POST /service-accounts/{id}/keys);
2. the key validates as the account (validate_and_increment_api_key and validate_api_key): its company only, acting
   for its sponsor;
3. the harness reads GET /capabilities with that key;
4. it stages a balanced verifikat with ?stage=true (POST /fiscal-periods/{id}/opening-balances/manual), the attest is
   decided with POST /pending-operations/{id}/approve, and the posted row carries the actor, the verified principal,
   the sponsor, a voucher number and debit = credit;
5. the decision reaches the harness as journal_entry.committed on GET /events, and that event row is written in the
   commit's own transaction: a connection killed before COMMIT loses the verifikat and the event together, one killed
   after COMMIT keeps both.

The walk runs through the real routes on the `client` fixture. The v1 routes are public_api's and not ported yet
(public_api.api.14 for the service accounts): those cases wait for them (needs_stub on the route rows), and the
receipt case also for agent's decision-receipt reader (api.agent.suggestion_log, agent.api.26) and
commitPendingOperation. The two crash cases run on a scratch database of their own (api.tests.fixtures.scratch), since
the `session` fixture never commits, and seed the harness through api.api_keys.service_accounts (create_service_account,
mint_service_account_key), the services the two v1 routes call, where the TS went through the routes; the commit is
the commit_journal_entry RPC under the service account as actor, as the TS's COMMIT_SQL. They wait for
bookkeeping.delta.29: the journal_entry.committed event_log row commit_journal_entry writes in its own transaction
(Accounted migration 20261016001100) is not in Fortknox's port yet.

The verified principal (stamp_journal_entry_verified_principal): committed_auth_role is the database role, never
Supabase's service_role (DECISIONS 2026-12-02), so 4-5 expects session_user; committed_auth_uid stays NULL as the TS has it,
the key path being a trusted writer with no verified person.

Dropped: 'the transport seam answers outside its grammar loudly' tests the PostgREST-over-pg shim the TS ran its
service-role client through, and the afterEach guard on it; Fortknox's routes take the session, so there is no shim.
"""

import contextlib
import hashlib
import itertools
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.agent.suggestion_log.provenance import operation_input_hash
from api.agent.suggestion_log.receipts import parse_decision_receipt
from api.api_keys.service import ApiKeyAuth, generate_api_key, validate_and_increment_api_key, validate_api_key
from api.api_keys.service_accounts import CallerActor, MintKeyInput, ServiceAccountCaller, ServiceAccountOk, create_service_account, mint_service_account_key
from api.app import app as flow_app
from api.bookkeeping import journal_rpc
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.common.db.postgres import create_async_engine
from api.events.dedupe_key import event_dedupe_key
from api.postgres import get_db_session
from api.tests.fixtures.pg import (
  Seeded,
  insert_balanced_lines,
  insert_company,
  insert_company_member,
  insert_draft_journal_entry,
  insert_user,
  scalar,
  seed_company,
)
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio

ACCOUNT_NAME = "Attestharness"
HARNESS_SCOPES = ["companies:read", "reports:read", "bookkeeping:write", "pending_operations:approve", "events:read"]
OWNER_SCOPES = ["service_accounts:manage", *HARNESS_SCOPES]
IB_LINES = [{"account_number": "1930", "amount": 10000}, {"account_number": "2081", "amount": -10000}]

SA_CREATE = "route:POST /api/v1/companies/[companyId]/service-accounts"
SA_MINT = "route:POST /api/v1/companies/[companyId]/service-accounts/[id]/keys"
CAPABILITIES = "route:GET /api/v1/companies/[companyId]/capabilities"
IB_MANUAL = "route:POST /api/v1/companies/[companyId]/fiscal-periods/[id]/opening-balances/manual"
APPROVE = "route:POST /api/v1/companies/[companyId]/pending-operations/[id]/approve"
ENTRY_GET = "route:GET /api/v1/companies/[companyId]/journal-entries/[id]"
COMMIT_PENDING = "api.agent.service.commit_pending_operation"
RECEIPTS = "api.agent.suggestion_log.receipts.parse_decision_receipt"
INPUT_HASH = "api.agent.suggestion_log.provenance.operation_input_hash"
COMMITTED_EVENT = "db_objects:function:commit_journal_entry"

HARNESS = f"{SA_CREATE}, {SA_MINT}"
STAGE_AND_APPROVE = f"{HARNESS}, {IB_MANUAL}, {APPROVE}, {COMMIT_PENDING}, {ENTRY_GET}"

_idempotency = itertools.count()


def headers(key: str, *, idempotent: bool = False) -> dict[str, str]:
  out = {"Authorization": f"Bearer {key}"}
  if idempotent:
    out["Idempotency-Key"] = f"pg-phase1-{next(_idempotency)}"
  return out


@dataclass(frozen=True, slots=True)
class Harness:
  owner_id: UUID
  company_id: UUID
  fiscal_period_id: UUID
  owner_key: str
  account_id: str
  api_key_id: str
  api_key: str


async def seed_harness(session: AsyncSession, client: httpx.AsyncClient) -> Harness:
  """Step 1. The owner's own key is seeded as Settings > API keys stores one (the SHA-256 of a real gnubok_sk_
  secret); everything after it goes through the v1 routes."""
  s = await seed_company(session)
  owner_key, owner_hash, owner_prefix = generate_api_key("live")
  await session.execute(
    text("""
      INSERT INTO api_keys (user_id, company_id, key_hash, key_prefix, name, scopes, sod_acknowledged_at, sod_acknowledged_by)
      VALUES (:u, :c, :h, :p, 'Ägarens nyckel', :scopes, now(), :u)
    """),
    {"u": s.user_id, "c": s.company_id, "h": owner_hash, "p": owner_prefix, "scopes": OWNER_SCOPES},
  )

  base = f"/v1/companies/{s.company_id}"
  created = await client.post(f"{base}/service-accounts", json={"name": ACCOUNT_NAME}, headers=headers(owner_key, idempotent=True))
  assert created.status_code == 201, created.text
  created_data = created.json()["data"]
  assert created_data | {"name": ACCOUNT_NAME, "company_id": str(s.company_id), "status": "active"} == created_data
  account_id = created_data["id"]

  # A key that both stages and approves is refused until the segregation of duties is acknowledged.
  mint_path = f"{base}/service-accounts/{account_id}/keys"
  refused = await client.post(mint_path, json={"name": "Harness", "scopes": HARNESS_SCOPES}, headers=headers(owner_key))
  assert refused.json()["error"]["code"] == "API_KEY_SOD_CONFLICT"

  minted = await client.post(mint_path, json={"name": "Harness", "scopes": HARNESS_SCOPES, "acknowledge_sod": True}, headers=headers(owner_key))
  assert minted.status_code == 201, minted.text
  minted_data = minted.json()["data"]
  assert minted_data["service_account_id"] == account_id
  assert minted_data["name"] == "Harness"
  return Harness(s.user_id, s.company_id, s.fiscal_period_id, owner_key, account_id, minted_data["id"], minted_data["key"])


async def stage_and_approve(client: httpx.AsyncClient, h: Harness) -> tuple[str, str]:
  """Step 4 in one go, for the cases that only need the posted result: stage, then approve with confirmation."""
  base = f"/v1/companies/{h.company_id}"
  staged = await client.post(
    f"{base}/fiscal-periods/{h.fiscal_period_id}/opening-balances/manual?stage=true", json={"lines": IB_LINES}, headers=headers(h.api_key, idempotent=True)
  )
  assert staged.status_code == 202
  operation_id = staged.json()["data"]["pending_operation_id"]
  approved = await client.post(f"{base}/pending-operations/{operation_id}/approve", json={"confirmed": True}, headers=headers(h.api_key, idempotent=True))
  assert approved.status_code == 200
  return operation_id, approved.json()["data"]["result"]["journal_entry_id"]


async def read_entry(client: httpx.AsyncClient, h: Harness, entry_id: str) -> dict[str, Any]:
  """GET /journal-entries/{id} with the harness key: the posting as a client reads it, decision receipts included."""
  response = await client.get(f"/v1/companies/{h.company_id}/journal-entries/{entry_id}", headers=headers(h.api_key))
  assert response.status_code == 200, response.text
  return response.json()["data"]


async def rows(session: AsyncSession, sql: str, **params: Any) -> list[dict[str, Any]]:
  return [dict(r) for r in (await session.execute(text(sql), params)).mappings()]


async def committed_events(session: AsyncSession, entry_id: UUID | str) -> list[dict[str, Any]]:
  return await rows(
    session,
    "SELECT user_id, company_id, dedupe_key, data FROM event_log WHERE entity_id = :id AND event_type = 'journal_entry.committed'",
    id=entry_id,
  )


class TestPhase1ExitCheck:
  @pytest.mark.needs_stub(f"{HARNESS}, {CAPABILITIES}")
  async def test_1_2_the_owner_creates_a_service_account_and_mints_its_key_over_v1_the_key_validates_as_the_account(
    self, session: AsyncSession, client: httpx.AsyncClient
  ) -> None:
    h = await seed_harness(session, client)
    # The sponsor also owns another company: the account's key must never reach it.
    other_company = await insert_company(session, h.owner_id)
    await insert_company_member(session, other_company, h.owner_id, "owner")

    row = await validate_and_increment_api_key(session, hashlib.sha256(h.api_key.encode()).hexdigest())
    assert row is not None
    assert {k: (str(v) if isinstance(v, UUID) else v) for k, v in row.items() if k in ("user_id", "api_key_id", "company_id", "service_account_id")} == {
      "user_id": str(h.owner_id),
      "api_key_id": h.api_key_id,
      "company_id": str(h.company_id),
      "service_account_id": h.account_id,
    }
    assert [str(c) for c in row["allowed_company_ids"]] == [str(h.company_id)]
    assert row["service_account_name"] == ACCOUNT_NAME

    # The same answer through the application's validation, as every door reads it.
    auth = await validate_api_key(session, h.api_key)
    assert isinstance(auth, ApiKeyAuth), auth
    assert (auth.user_id, auth.company_id, auth.api_key_id) == (str(h.owner_id), str(h.company_id), h.api_key_id)
    assert auth.allowed_company_ids == [str(h.company_id)]
    assert auth.service_account is not None and (auth.service_account.id, auth.service_account.name) == (h.account_id, ACCOUNT_NAME)
    assert sorted(auth.scopes) == sorted(HARNESS_SCOPES)

    # Stored only as its hash, owned by the sponsor and the company, the SoD acknowledgement recorded.
    stored = await rows(
      session,
      "SELECT user_id, company_id, service_account_id, sod_acknowledged_at IS NOT NULL AS sod_acknowledged FROM api_keys WHERE id = :id",
      id=h.api_key_id,
    )
    assert stored == [{"user_id": h.owner_id, "company_id": h.company_id, "service_account_id": UUID(h.account_id), "sod_acknowledged": True}]

    # The other company of the sponsor answers like an unknown one.
    foreign = await client.get(f"/v1/companies/{other_company}/capabilities", headers=headers(h.api_key))
    assert foreign.status_code == 404

  @pytest.mark.needs_stub(f"{HARNESS}, {CAPABILITIES}")
  async def test_3_the_harness_reads_the_capabilities_of_its_company_with_the_service_account_key(
    self, session: AsyncSession, client: httpx.AsyncClient
  ) -> None:
    h = await seed_harness(session, client)
    response = await client.get(f"/v1/companies/{h.company_id}/capabilities", headers=headers(h.api_key))
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["jurisdiction"] == "SE"
    assert data["ledger_currency"] == "SEK"
    modules = {m["id"]: m for m in data["modules"]}
    assert {k: modules["ledger"][k] for k in ("kind", "status", "reasons")} == {"kind": "kernel", "status": "active", "reasons": []}
    assert {k: modules["platform"][k] for k in ("kind", "status")} == {"kind": "kernel", "status": "active"}
    for mod in data["modules"]:
      assert mod["status"] in ("active", "off", "needs_plan", "unsupported")

  @pytest.mark.needs_stub(STAGE_AND_APPROVE)
  async def test_4_5_the_harness_stages_a_balanced_verifikat_the_attest_is_approved_and_the_decision_arrives_on_the_event_feed(
    self, session: AsyncSession, client: httpx.AsyncClient
  ) -> None:
    h = await seed_harness(session, client)
    base = f"/v1/companies/{h.company_id}"

    # Stage. Nothing is posted yet.
    staged = await client.post(
      f"{base}/fiscal-periods/{h.fiscal_period_id}/opening-balances/manual?stage=true", json={"lines": IB_LINES}, headers=headers(h.api_key, idempotent=True)
    )
    assert staged.status_code == 202, staged.text
    staged_data = staged.json()["data"]
    assert {k: staged_data[k] for k in ("operation_type", "status", "risk_level", "actor_type", "actor_id", "actor_label")} == {
      "operation_type": "set_opening_balances_manual",
      "status": "pending",
      "risk_level": "high",
      "actor_type": "service_account",
      "actor_id": h.api_key_id,
      "actor_label": ACCOUNT_NAME,
    }
    operation_id = staged_data["pending_operation_id"]
    assert await rows(session, "SELECT company_id, user_id, status, actor_type, actor_label FROM pending_operations WHERE id = :id", id=operation_id) == [
      {"company_id": h.company_id, "user_id": h.owner_id, "status": "pending", "actor_type": "service_account", "actor_label": ACCOUNT_NAME}
    ]
    assert await scalar(session, "SELECT count(*) FROM journal_entries WHERE company_id = :c", c=h.company_id) == 0

    # The attest. A high-risk operation needs the explicit confirmation, and without it nothing is consumed.
    approve_path = f"{base}/pending-operations/{operation_id}/approve"
    unconfirmed = await client.post(approve_path, json={}, headers=headers(h.api_key, idempotent=True))
    assert unconfirmed.json()["error"]["code"] == "PENDING_OPERATION_CONFIRMATION_REQUIRED"

    # The service account may approve its own staging: its key carries pending_operations:approve (minted with the
    # SoD acknowledgement) and has no unattended ceiling, and set_opening_balances_manual is not an operation only a
    # person may approve in the web app.
    approved = await client.post(approve_path, json={"confirmed": True}, headers=headers(h.api_key, idempotent=True))
    assert approved.status_code == 200, approved.text
    approved_data = approved.json()["data"]
    assert (approved_data["status"], approved_data["task_state"]) == ("committed", "completed")
    entry_id = approved_data["result"]["journal_entry_id"]
    assert entry_id

    # The posting: actor, verified principal, sponsor, voucher, balance.
    [entry] = await rows(
      session,
      """SELECT user_id, status, voucher_series, voucher_number, source_type, commit_method,
                committed_actor_type, committed_actor_label, committed_auth_role, committed_auth_uid
           FROM journal_entries WHERE id = :id""",
      id=entry_id,
    )
    voucher_number = entry.pop("voucher_number")
    assert entry == {
      "user_id": h.owner_id,
      "status": "posted",
      "voucher_series": "A",
      "source_type": "opening_balance",
      "commit_method": "api_key",
      "committed_actor_type": "service_account",
      "committed_actor_label": ACCOUNT_NAME,
      "committed_auth_role": await scalar(session, "SELECT session_user::text"),
      "committed_auth_uid": None,
    }
    assert voucher_number > 0
    assert await rows(
      session,
      """SELECT sum(debit_amount)::float8 AS debit, sum(credit_amount)::float8 AS credit, count(*)::int AS lines
           FROM journal_entry_lines WHERE journal_entry_id = :id""",
      id=entry_id,
    ) == [{"debit": 10000, "credit": 10000, "lines": 2}]
    assert await rows(session, "SELECT user_id, actor_type, actor_label FROM audit_log WHERE record_id = :id AND action = 'COMMIT'", id=entry_id) == [
      {"user_id": h.owner_id, "actor_type": "service_account", "actor_label": ACCOUNT_NAME}
    ]
    # The client's read of the posting answers (receipts are read, not unknown); what they hold is the receipt case.
    read = await read_entry(client, h, entry_id)
    assert (read["id"], read["voucher_number"]) == (entry_id, voucher_number)
    assert isinstance(read["decision_receipts"], list)
    assert await rows(
      session, "SELECT status, result_data->>'journal_entry_id' AS journal_entry_id FROM pending_operations WHERE id = :id", id=operation_id
    ) == [{"status": "committed", "journal_entry_id": entry_id}]

    # The decision as an event: the harness polls the feed with its own key.
    feed = await client.get("/events", params={"types": "journal_entry.committed"}, headers=headers(h.api_key))
    assert feed.status_code == 200, feed.text
    events = [e for e in feed.json()["data"] if e["entity_id"] == entry_id]
    assert len(events) == 1
    assert events[0]["event_type"] == "journal_entry.committed"
    announced = events[0]["data"]["entry"]
    assert {k: announced[k] for k in ("id", "status", "voucher_number", "committed_actor_type", "committed_actor_label")} == {
      "id": entry_id,
      "status": "posted",
      "voucher_number": voucher_number,
      "committed_actor_type": "service_account",
      "committed_actor_label": ACCOUNT_NAME,
    }
    # One row however many writers announced it (the RPC's outbox row and the bus handler share the dedupe key).
    stored = await committed_events(session, entry_id)
    assert len(stored) == 1
    assert stored[0]["dedupe_key"] == event_dedupe_key("journal_entry.committed", entry_id)

  # "Every new posting has an actor and a receipt", the receipt half. A posting that a service account staged and that
  # was approved through a pending operation answers a decision receipt on GET /journal-entries/{id}:
  # commitPendingOperation records one suggestion_log row of kind 'operation' per voucher the approval posted, after
  # the commit and never as part of it, and the reader joins the pending operation (who staged it) and the voucher
  # (the approving credential's label) onto it.
  @pytest.mark.needs_stub(f"{STAGE_AND_APPROVE}, {RECEIPTS}, {INPUT_HASH}")
  async def test_receipt_a_posting_staged_by_the_service_account_and_approved_answers_a_decision_receipt_naming_the_pending_operation(
    self, session: AsyncSession, client: httpx.AsyncClient
  ) -> None:
    h = await seed_harness(session, client)
    operation_id, entry_id = await stage_and_approve(client, h)
    read = await read_entry(client, h, entry_id)
    assert len(read["decision_receipts"]) == 1
    receipt = read["decision_receipts"][0]
    parse_decision_receipt(receipt)
    expected = {
      "subject_kind": "operation",
      "outcome": "accepted",
      "decided_by": {"actor_type": "service_account", "user_id": str(h.owner_id), "label": ACCOUNT_NAME, "commit_method": "api_key"},
      "proposed_by": {
        "pending_operation_id": operation_id,
        "operation_type": "set_opening_balances_manual",
        "actor_type": "service_account",
        "actor_id": h.api_key_id,
        "label": ACCOUNT_NAME,
        "risk_level": "high",
      },
      "chosen": {"source": "pending_operation", "source_id": operation_id, "matches_final": True},
      "booked": {"journal_entry_id": entry_id, "voucher": f"A{read['voucher_number']}", "entry_status": "posted"},
      "confidence": {"value": None, "basis": None},
      # The key approved its own staging, unattended: it has no ceiling.
      "policy_version": "staged-approval.1;approver=credential;unattended_limit=none",
      "confidence_band": "direct",
      "checks": None,
    }
    for key, value in expected.items():
      if isinstance(value, dict):
        assert {k: receipt[key][k] for k in value} == value, key
      else:
        assert receipt[key] == value, key

    # The hash names the approved preview: recomputable from the committed (immutable) pending_operations row.
    [op] = await rows(session, "SELECT status, operation_type, params, preview_data FROM pending_operations WHERE id = :id", id=operation_id)
    assert op["status"] == "committed"
    assert receipt["input_hash"] == operation_input_hash(operation_type=op["operation_type"], params=op["params"], preview=op["preview_data"])

    # In the log itself: one row, the operation as its subject.
    assert await rows(
      session,
      """SELECT kind, pending_operation_id, final->>'journal_entry_id' AS journal_entry_id, outcome, acted_on, actor_type, resolved_by
           FROM suggestion_log WHERE company_id = :c""",
      c=h.company_id,
    ) == [
      {
        "kind": "operation",
        "pending_operation_id": UUID(operation_id),
        "journal_entry_id": entry_id,
        "outcome": "accepted",
        "acted_on": 0,
        "actor_type": "service_account",
        "resolved_by": h.owner_id,
      }
    ]

  @pytest.mark.needs_stub(f"{HARNESS}, {CAPABILITIES}")
  async def test_refuses_the_key_of_a_suspended_account_a_demoted_sponsor_stops_the_harness(self, session: AsyncSession, client: httpx.AsyncClient) -> None:
    h = await seed_harness(session, client)
    other_owner = await insert_user(session)
    await insert_company_member(session, h.company_id, other_owner, "owner")
    await session.execute(
      text("UPDATE company_members SET role = 'member' WHERE company_id = :c AND user_id = :u"),
      {"c": h.company_id, "u": h.owner_id},
    )
    response = await client.get(f"/v1/companies/{h.company_id}/capabilities", headers=headers(h.api_key))
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "SERVICE_ACCOUNT_SUSPENDED"


# Step 5 on connections that really commit.


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "phase1_exit_check") as url:
    yield url


@pytest_asyncio.fixture
async def engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  eng = create_async_engine(dsn=scratch_url, application_name="test_phase1_exit_check", pool_size=4, pool_recycle=-1)
  try:
    yield eng
  finally:
    await eng.dispose()


async def committed[T](engine: AsyncEngine, fn: Callable[[AsyncSession], Awaitable[T]]) -> T:
  async with AsyncSession(engine, expire_on_commit=False) as s:
    result = await fn(s)
    await s.commit()
  return result


@dataclass(frozen=True, slots=True)
class CrashHarness:
  seed: Seeded
  api_key: str
  entry_id: UUID


async def seed_crash_harness(engine: AsyncEngine) -> CrashHarness:
  """The harness as the two v1 routes leave it (through the services they call), and a balanced draft verifikat of
  the sponsor's."""

  async def go(s: AsyncSession) -> CrashHarness:
    seed = await seed_company(s)
    caller = ServiceAccountCaller(
      user_id=str(seed.user_id), scopes=OWNER_SCOPES, service_account=None, actor=CallerActor(type="api_key", label="Ägarens nyckel")
    )
    account = await create_service_account(s, seed.company_id, caller, name=ACCOUNT_NAME)
    assert isinstance(account, ServiceAccountOk), account
    minted = await mint_service_account_key(
      s, seed.company_id, caller, account.value.id, MintKeyInput(scopes=HARNESS_SCOPES, name="Harness", acknowledge_sod=True)
    )
    assert isinstance(minted, ServiceAccountOk), minted
    entry_id = await insert_draft_journal_entry(s, seed, description="Attest via harness")
    await insert_balanced_lines(s, entry_id, 1250)
    return CrashHarness(seed, minted.value.secret, entry_id)

  return await committed(engine, go)


async def commit_as_service_account(s: AsyncSession, h: CrashHarness) -> int:
  """COMMIT_SQL: commit_journal_entry(company, entry, 'api_key', NULL, 'service_account', ACCOUNT_NAME)."""
  actor = CommitActor(type="service_account", label=ACCOUNT_NAME)  # type: ignore[arg-type]
  result = await run_with_actor(actor, lambda: journal_rpc.commit_journal_entry(s, h.seed.company_id, h.entry_id, "api_key", None))
  return result["voucher_number"]


@contextlib.asynccontextmanager
async def doomed_connection(engine: AsyncEngine) -> AsyncIterator[AsyncConnection]:
  """A connection of its own that is killed below and must not go back to the pool."""
  conn = await engine.connect()
  try:
    yield conn
  finally:
    with contextlib.suppress(Exception):
      await conn.invalidate()
    with contextlib.suppress(Exception):
      await conn.close()


async def crash(engine: AsyncEngine, conn: AsyncConnection) -> None:
  """Kill the backend behind `conn`, the way a crashed function or a dropped connection ends a request."""
  pid = (await conn.execute(text("SELECT pg_backend_pid()"))).scalar_one()
  async with engine.connect() as killer:
    assert (await killer.execute(text("SELECT pg_terminate_backend(:p)"), {"p": pid})).scalar_one() is True


async def entry_state(engine: AsyncEngine, entry_id: UUID) -> dict[str, Any]:
  async with AsyncSession(engine) as s:
    [row] = await rows(s, "SELECT status, voucher_number FROM journal_entries WHERE id = :id", id=entry_id)
    return row


async def events_of(engine: AsyncEngine, entry_id: UUID) -> list[dict[str, Any]]:
  async with AsyncSession(engine) as s:
    return await committed_events(s, entry_id)


@pytest.mark.needs_stub(COMMITTED_EVENT)
class TestTheEventIsWrittenInTheCommitTransaction:
  async def test_5_a_crash_before_commit_loses_verifikat_and_event_together(self, engine: AsyncEngine) -> None:
    h = await seed_crash_harness(engine)

    async with doomed_connection(engine) as conn:
      s = AsyncSession(bind=conn, expire_on_commit=False)
      assert await commit_as_service_account(s, h) > 0
      # Inside the transaction both exist ...
      assert await rows(
        s,
        """SELECT (SELECT status FROM journal_entries WHERE id = :id) AS status,
                  (SELECT count(*)::int FROM event_log WHERE entity_id = :id AND event_type = 'journal_entry.committed') AS events""",
        id=h.entry_id,
      ) == [{"status": "posted", "events": 1}]
      # ... and neither is visible to anyone else before COMMIT.
      assert await events_of(engine, h.entry_id) == []

      await crash(engine, conn)

    assert await entry_state(engine, h.entry_id) == {"status": "draft", "voucher_number": 0}
    assert await events_of(engine, h.entry_id) == []

  async def test_5_a_crash_after_commit_keeps_both_and_the_harness_reads_the_event_back_on_the_feed(self, engine: AsyncEngine) -> None:
    h = await seed_crash_harness(engine)

    async with doomed_connection(engine) as conn:
      s = AsyncSession(bind=conn, expire_on_commit=False)
      voucher_number = await commit_as_service_account(s, h)
      await s.commit()
      await crash(engine, conn)

    assert await entry_state(engine, h.entry_id) == {"status": "posted", "voucher_number": voucher_number}
    stored = await events_of(engine, h.entry_id)
    assert len(stored) == 1
    assert (stored[0]["user_id"], stored[0]["company_id"]) == (h.seed.user_id, h.seed.company_id)

    # Nothing in process announced it (no event bus ran): the feed has it from the outbox row alone.
    async with AsyncSession(engine, expire_on_commit=False) as feed_session:
      flow_app.dependency_overrides[get_db_session] = lambda: feed_session
      try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=flow_app), base_url="http://test") as client:
          feed = await client.get("/events", params={"types": "journal_entry.committed"}, headers=headers(h.api_key))
      finally:
        flow_app.dependency_overrides.pop(get_db_session, None)
    assert feed.status_code == 200, feed.text
    [event] = [e for e in feed.json()["data"] if e["entity_id"] == str(h.entry_id)]
    entry = event["data"]["entry"]
    assert {k: entry[k] for k in ("id", "voucher_number", "commit_method", "committed_actor_type", "committed_actor_label")} == {
      "id": str(h.entry_id),
      "voucher_number": voucher_number,
      "commit_method": "api_key",
      "committed_actor_type": "service_account",
      "committed_actor_label": ACCOUNT_NAME,
    }
