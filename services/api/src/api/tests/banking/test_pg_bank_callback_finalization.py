"""Port of tests/pg/bank-callback-finalization.pg.test.ts (20): the read_bank_callback_configuration and
finalize_bank_callback RPCs (api.cash_accounts.configuration), with the supersession and promotion they run and the
kept configuration-writer guard.

Caller roles become session contexts (pg_world). "denies read and write access to %s" was the two functions' EXECUTE
grant (service role only): Fortknox has no database roles (PLAN 4.1 step 4), so the case asserts what replaced the
grant, that no SQL function of either name is left for a database caller (DECISIONS banking.tests.01). The `disconnect`
row of "rejects a changed %s" calls disconnect_bank_connection, mcp's RPC and still a stub, so it waits for mcp
(needs_stub). The two coordination cases run on a scratch database of this module's own.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.auth.bank_session_revocation import claim_bank_session_revocation
from api.bookkeeping.journal_rpc import commit_journal_entry
from api.cash_accounts.configuration import finalize_bank_callback_rpc, read_bank_callback_configuration
from api.mcp import service as mcp_service
from api.tests.banking.pg_world import (
  as_service,
  backend_pid,
  bank_configuration_token,
  pending_refusal,
  refusal,
  scalar,
  scratch_engine_for,
  statement_timeout,
  subset,
  wait_blocked,
)
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio

IBAN = "SE0000000000000000000071"
ACCOUNTS: list[dict[str, Any]] = [
  {"uid": "callback-a", "currency": "SEK", "iban": IBAN, "enabled": True, "dedup_scope": IBAN},
  {"uid": "callback-b", "currency": "EUR", "iban": "SE0000000000000000000072", "enabled": True, "dedup_scope": "SE0000000000000000000072"},
]
MIRRORS: list[dict[str, Any]] = [
  {"uid": a["uid"], "ledger_account": "1930" if i == 0 else "1932", "reuse_cash_account_id": None} for i, a in enumerate(ACCOUNTS)
]
CHARTS: list[dict[str, Any]] = [
  {
    "account_number": m["ledger_account"],
    "account_name": "Callback bank",
    "account_class": 1,
    "account_group": "19",
    "account_type": "asset",
    "normal_balance": "debit",
  }
  for m in MIRRORS
]

STATE = """SELECT jsonb_build_object(
  'connections', (SELECT jsonb_agg(to_jsonb(b) ORDER BY id) FROM bank_connections b WHERE company_id = :c),
  'cash', (SELECT jsonb_agg(to_jsonb(c) ORDER BY id) FROM cash_accounts c WHERE company_id = :c),
  'chart', (SELECT jsonb_agg(to_jsonb(c) ORDER BY account_number) FROM chart_of_accounts c WHERE company_id = :c),
  'transactions', (SELECT jsonb_agg(to_jsonb(t) ORDER BY id) FROM transactions t WHERE company_id = :c))"""


@dataclass(frozen=True, slots=True)
class World:
  session: AsyncSession
  owner: Seeded
  connection_id: UUID
  oauth_state: str
  new_session: str

  def on(self, session: AsyncSession) -> "World":
    return World(session, self.owner, self.connection_id, self.oauth_state, self.new_session)

  async def snapshot(self) -> dict[str, Any]:
    return await read_bank_callback_configuration(self.session, self.owner.company_id, self.owner.user_id, self.connection_id, self.oauth_state)

  async def finalize(self, expected: str, **o: Any) -> dict[str, Any]:
    def js(value: Any) -> Any:
      return json.loads(json.dumps(value))

    return await finalize_bank_callback_rpc(
      self.session,
      o.get("company", self.owner.company_id),
      o.get("actor", self.owner.user_id),
      o.get("id", self.connection_id),
      o.get("state", self.oauth_state),
      expected,
      self.new_session,
      "2027-01-01T00:00:00Z",
      js(o.get("accounts", ACCOUNTS)),
      js(o.get("mirrors", MIRRORS)),
      js(o.get("charts", CHARTS)),
      js(o.get("pairs", {})),
    )

  async def state(self) -> dict[str, Any]:
    return await scalar(self.session, STATE, c=self.owner.company_id)

  async def sql(self, statement: str, **params: Any) -> None:
    await self.session.execute(text(statement), params)

  async def reconnect(self, prior: list[Any] | None = None) -> None:
    await self.sql(
      "UPDATE bank_connections SET status = 'expired', session_id = :s, accounts_data = CAST(:a AS jsonb) WHERE id = :id",
      id=self.connection_id,
      s=str(uuid4()),
      a=json.dumps(ACCOUNTS if prior is None else prior),
    )

  async def cash(self, ledger: str = "1930", uid: str = "callback-a", currency: str = "SEK", iban: str | None = IBAN, conn: UUID | None = None) -> str:
    id_ = uuid4()
    await self.sql(
      """INSERT INTO cash_accounts(id, company_id, ledger_account, currency, bank_connection_id, external_uid, iban, is_primary)
         VALUES (:id, :c, :l, :cur, :b, :u, :iban, :primary)""",
      id=id_,
      c=self.owner.company_id,
      l=ledger,
      cur=currency,
      b=conn or self.connection_id,
      u=uid,
      iban=iban,
      primary=ledger == "1930",
    )
    return str(id_)

  async def assert_rollback(self, expected: str, code: str, **overrides: Any) -> None:
    before = await self.state()
    assert (await refusal(self.session, self.finalize(expected, **overrides))).code == code
    assert await self.state() == before

  async def sibling(self, *, provider: str = "seb-se", bank: str = "Callback bank", status: str = "expired", accounts: list[Any], **extra: Any) -> UUID:
    id_ = uuid4()
    await self.sql(
      """INSERT INTO bank_connections(id, company_id, user_id, provider, bank_name, status, session_id, accounts_data, initial_sync_completed_at)
         VALUES (:id, :c, :u, :p, :b, :st, :s, CAST(:a AS jsonb), CAST(CAST(:done AS text) AS timestamptz))""",
      id=id_,
      c=self.owner.company_id,
      u=self.owner.user_id,
      p=provider,
      b=bank,
      st=status,
      s=extra.get("session", str(uuid4())),
      a=json.dumps(accounts),
      done=extra.get("initial_sync_completed_at"),
    )
    return id_


def by(rows: list[dict[str, Any]], key: str, value: Any) -> dict[str, Any]:
  return next(r for r in rows if r[key] == value)


async def set_up(session: AsyncSession) -> World:
  owner = await seed_company(session)
  w = World(session, owner, uuid4(), str(uuid4()), str(uuid4()))
  await w.sql(
    """INSERT INTO bank_connections(id, company_id, user_id, bank_name, provider, status, oauth_state)
       VALUES (:id, :c, :u, 'Callback bank', 'seb-se', 'pending', :st)""",
    id=w.connection_id,
    c=owner.company_id,
    u=owner.user_id,
    st=w.oauth_state,
  )
  return w


@pytest_asyncio.fixture
async def w(session: AsyncSession) -> World:
  return await set_up(session)


async def disconnect(w: World, token: str) -> None:
  await mcp_service.disconnect_bank_connection(w.session, str(w.owner.company_id), str(w.owner.user_id), str(w.connection_id), token)


class TestAtomicCallbackFinalization:
  async def test_commits_oauth_consumption_chart_rows_and_all_mirrors_together_as_service_role(self, w: World) -> None:
    await as_service(w.session)
    read = await w.snapshot()
    receipt = await w.finalize(read["token"])
    assert subset(
      receipt,
      {
        "connection": {"id": str(w.connection_id), "company_id": str(w.owner.company_id), "user_id": str(w.owner.user_id)},
        "old_session_id": None,
        "superseded": [],
        "accounts": [{**a, "ledger_account": MIRRORS[i]["ledger_account"]} for i, a in enumerate(ACCOUNTS)],
      },
    )
    after = await w.state()
    assert subset(after["connections"][0], {"status": "pending_selection", "oauth_state": None, "session_id": w.new_session})
    assert sorted(c["external_uid"] for c in after["cash"]) == ["callback-a", "callback-b"]
    assert len(after["chart"]) == 2

  @pytest.mark.parametrize("kind", ["empty", "disabled"])
  async def test_accepts_a_picker_without_creating_cash_or_chart_rows(self, w: World, kind: str) -> None:
    accounts = [] if kind == "empty" else [{**a, "enabled": False} for a in ACCOUNTS]
    receipt = await w.finalize((await w.snapshot())["token"], accounts=accounts, mirrors=[], charts=[])
    assert len(receipt["accounts"]) == (0 if kind == "empty" else 2)
    state = await w.state()
    assert state["cash"] is None
    assert state["chart"] is None

  async def test_preserves_current_observations_explicit_scopes_and_disabled_choices_after_preparation(self, w: World) -> None:
    await w.reconnect([{**a, "enabled": False} for a in ACCOUNTS])
    token = (await w.snapshot())["token"]
    await w.sql(
      """UPDATE bank_connections SET accounts_data = jsonb_set(accounts_data, '{0}', accounts_data->0 || CAST(:patch AS jsonb)),
           last_synced_at = '2026-09-22T00:00:00Z' WHERE id = :id""",
      id=w.connection_id,
      patch='{"balance":918.2,"balance_updated_at":"2026-09-22T00:00:00Z","accepted_history_days":90,"dedup_scope":"current-scope"}',
    )
    assert (await w.snapshot())["token"] == token
    result = await w.finalize(token, accounts=[{**a, "enabled": True, "balance": -99} for a in ACCOUNTS])
    assert subset(result["accounts"][0], {"enabled": False, "balance": 918.2, "accepted_history_days": 90, "dedup_scope": "current-scope"})
    assert "balance" not in result["accounts"][1]
    assert subset(by((await w.state())["cash"], "ledger_account", "1930"), {"enabled": False, "balance": 918.2})

  @pytest.mark.parametrize(
    "change",
    ["state", pytest.param("disconnect", marks=pytest.mark.needs_stub("api.mcp.service.disconnect_bank_connection")), "cash", "selection"],
  )
  async def test_rejects_a_changed_value_with_no_partial_writes(self, w: World, change: str) -> None:
    await w.reconnect()
    token = (await w.snapshot())["token"]
    if change == "state":
      await w.sql("UPDATE bank_connections SET oauth_state = :s WHERE id = :id", s=str(uuid4()), id=w.connection_id)
    if change == "disconnect":
      await disconnect(w, token)
    if change == "cash":
      await w.cash()
    if change == "selection":
      await w.sql("UPDATE bank_connections SET accounts_data = jsonb_set(accounts_data, '{0,enabled}', 'false') WHERE id = :id", id=w.connection_id)
    await w.assert_rollback(token, "PT409")

  async def test_refuses_replay_even_with_a_freshly_computed_token(self, w: World) -> None:
    await w.finalize((await w.snapshot())["token"])
    token = await bank_configuration_token(w.session, w.owner.company_id)
    await w.assert_rollback(token, "PT409")

  @pytest.mark.parametrize("who", ["anon", "authenticated"])
  async def test_denies_read_and_write_access(self, w: World, who: str) -> None:
    # The service-role-only EXECUTE grants: no SQL function of either name is left for a database caller to execute.
    for name in ("read_bank_callback_configuration", "finalize_bank_callback"):
      functions = "SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = 'public' AND p.proname = :name"
      assert await scalar(w.session, functions, name=name) == 0

  @pytest.mark.parametrize("kind", ["viewer", "foreign-actor", "wrong-state", "wrong-connection"])
  async def test_refuses_through_the_service_client(self, w: World, kind: str) -> None:
    token = (await w.snapshot())["token"]
    if kind == "viewer":
      await w.sql("UPDATE company_members SET role = 'viewer' WHERE company_id = :c", c=w.owner.company_id)
    await as_service(w.session)
    overrides: dict[str, Any] = {}
    if kind == "foreign-actor":
      overrides["actor"] = uuid4()
    if kind == "wrong-state":
      overrides["state"] = str(uuid4())
    if kind == "wrong-connection":
      overrides["id"] = uuid4()
    expected = {"wrong-state": "PT409", "wrong-connection": "P0002"}.get(kind, "42501")
    assert (await refusal(w.session, w.finalize(token, **overrides))).code == expected

  @pytest.mark.parametrize(
    "overrides",
    [
      {"accounts": [ACCOUNTS[0], ACCOUNTS[0]]},
      {"mirrors": [MIRRORS[0]]},
      {"mirrors": [{**m, "ledger_account": "1930"} for m in MIRRORS]},
      {"mirrors": [*MIRRORS, {"uid": "unknown", "ledger_account": "1933"}]},
      {"accounts": [{**ACCOUNTS[0], "enabled": "true"}]},
      {"mirrors": [{**m, "ledger_account": "2440"} for m in MIRRORS]},
      {"charts": [*CHARTS, {**CHARTS[0], "account_number": "1939"}]},
    ],
    ids=["duplicate uid", "missing mirror", "duplicate ledger", "unknown mirror", "invalid enabled", "non-bank ledger", "unrelated chart"],
  )
  async def test_refuses_input(self, w: World, overrides: dict[str, Any]) -> None:
    await w.assert_rollback((await w.snapshot())["token"], "22023", **overrides)

  async def test_retains_existing_chart_names_and_cash_primary_identity(self, w: World) -> None:
    id_ = await w.cash()
    await w.sql(
      """INSERT INTO chart_of_accounts(company_id, user_id, account_number, account_name, account_class, account_group, account_type, normal_balance)
         VALUES (:c, :u, '1930', 'Custom bank', 1, '19', 'asset', 'debit')""",
      c=w.owner.company_id,
      u=w.owner.user_id,
    )
    await w.finalize((await w.snapshot())["token"], mirrors=[{**MIRRORS[0], "reuse_cash_account_id": id_}, MIRRORS[1]])
    state = await w.state()
    assert subset(by(state["cash"], "id", id_), {"is_primary": True, "external_uid": "callback-a"})
    assert by(state["chart"], "account_number", "1930")["account_name"] == "Custom bank"

  async def test_rekeys_both_existing_cash_ids_when_provider_uids_are_permuted(self, w: World) -> None:
    same_currency = [{**a, "currency": "SEK"} for a in ACCOUNTS]
    await w.reconnect([{**a, "dedup_scope": f"scope-{i}"} for i, a in enumerate(same_currency)])
    first = await w.cash()
    second = await w.cash("1932", "callback-b", "SEK", ACCOUNTS[1]["iban"])
    swapped = [{**a, "uid": same_currency[1 - i]["uid"]} for i, a in enumerate(same_currency)]
    result = await w.finalize(
      (await w.snapshot())["token"],
      accounts=swapped,
      mirrors=[
        {**MIRRORS[0], "uid": swapped[0]["uid"], "reuse_cash_account_id": first},
        {**MIRRORS[1], "uid": swapped[1]["uid"], "reuse_cash_account_id": second},
      ],
    )
    assert [a["dedup_scope"] for a in result["accounts"]] == ["scope-0", "scope-1"]
    cash = (await w.state())["cash"]
    assert by(cash, "id", first)["external_uid"] == "callback-b"
    assert by(cash, "id", second)["external_uid"] == "callback-a"

  async def test_pairs_one_no_iban_account_while_retaining_disabled_choice_cash_id_and_scope(self, w: World) -> None:
    await w.reconnect([{"uid": "old-card", "currency": "SEK", "enabled": False, "dedup_scope": "old-scope"}])
    id_ = await w.cash("1930", "old-card", "SEK", None)
    result = await w.finalize(
      (await w.snapshot())["token"],
      accounts=[{"uid": "new-card", "currency": "SEK", "enabled": False}],
      mirrors=[{"uid": "new-card", "ledger_account": "1930", "reuse_cash_account_id": id_}],
      charts=[CHARTS[0]],
      pairs={"new-card": "old-card"},
    )
    assert subset(result["accounts"][0], {"uid": "new-card", "enabled": False, "dedup_scope": "old-scope"})
    assert subset((await w.state())["cash"][0], {"id": id_, "external_uid": "new-card", "enabled": False})

  async def test_refuses_an_ambiguous_no_iban_pairing_without_writes(self, w: World) -> None:
    await w.reconnect([{"uid": "old-1", "currency": "SEK"}, {"uid": "old-2", "currency": "SEK"}])
    await w.assert_rollback(
      (await w.snapshot())["token"],
      "PT409",
      accounts=[{"uid": "new", "currency": "SEK", "enabled": False}],
      mirrors=[],
      charts=[],
      pairs={"new": "old-1"},
    )

  async def test_refuses_a_retained_uid_with_changed_physical_identity(self, w: World) -> None:
    await w.reconnect([{**ACCOUNTS[0], "iban": "SE9999"}])
    await w.assert_rollback((await w.snapshot())["token"], "PT409")

  async def test_does_not_transfer_observations_between_currency_pockets_sharing_an_iban(self, w: World) -> None:
    await w.reconnect(
      [
        {"uid": "old-eur", "currency": "EUR", "iban": IBAN, "dedup_scope": "eur-scope", "enabled": False},
        {"uid": "old-sek", "currency": "SEK", "iban": IBAN, "dedup_scope": "sek-scope", "enabled": True},
      ]
    )
    result = await w.finalize((await w.snapshot())["token"], accounts=[ACCOUNTS[0]], mirrors=[MIRRORS[0]], charts=[CHARTS[0]])
    assert subset(result["accounts"][0], {"enabled": True, "dedup_scope": "sek-scope"})

  async def test_rolls_back_supersession_transaction_reassignment_chart_and_first_mirror_on_a_late_second_mirror_failure(self, w: World) -> None:
    await w.reconnect([{**a, "balance": "invalid-number", "balance_updated_at": "2026-09-22T00:00:00Z"} if i == 1 else a for i, a in enumerate(ACCOUNTS)])
    sibling = await w.sibling(accounts=[ACCOUNTS[0]], initial_sync_completed_at="2026-06-01T00:00:00Z")
    id_ = await w.cash("1930", "callback-a", "SEK", IBAN, sibling)
    await w.sql(
      """INSERT INTO transactions(company_id, user_id, currency, date, amount, description, cash_account_id, bank_connection_id)
         VALUES (:c, :u, 'SEK', '2026-06-01', -100, 'Callback rollback fixture', :cash, :b)""",
      c=w.owner.company_id,
      u=w.owner.user_id,
      cash=id_,
      b=sibling,
    )
    await w.assert_rollback((await w.snapshot())["token"], "22P02", mirrors=[{**MIRRORS[0], "reuse_cash_account_id": id_}, MIRRORS[1]])

  async def test_retains_posted_journals_and_anchors_while_superseding_and_promoting_the_same_cash_id(self, w: World) -> None:
    sibling = await w.sibling(accounts=[ACCOUNTS[0]])
    tx_id, entry_id = uuid4(), uuid4()
    cash_id = await w.cash("1930", "callback-a", "SEK", IBAN, sibling)
    await w.sql(
      """INSERT INTO journal_entries(id, company_id, user_id, fiscal_period_id, entry_date, description, status, source_type, voucher_number)
         VALUES (:id, :c, :u, :p, '2026-06-01', 'PG callback voucher', 'draft', 'manual', 0)""",
      id=entry_id,
      c=w.owner.company_id,
      u=w.owner.user_id,
      p=w.owner.fiscal_period_id,
    )
    await w.sql(
      "INSERT INTO journal_entry_lines(journal_entry_id, account_number, debit_amount, credit_amount) VALUES (:id, '1930', 0, 100), (:id, '2999', 100, 0)",
      id=entry_id,
    )
    await commit_journal_entry(w.session, w.owner.company_id, entry_id)
    await w.sql(
      """INSERT INTO transactions(id, company_id, user_id, currency, date, amount, description, cash_account_id, bank_connection_id, journal_entry_id)
         VALUES (:id, :c, :u, 'SEK', '2026-06-01', -100, 'Callback anchor fixture', :cash, :b, :je)""",
      id=tx_id,
      c=w.owner.company_id,
      u=w.owner.user_id,
      cash=cash_id,
      b=sibling,
      je=entry_id,
    )
    journal = """SELECT jsonb_build_object('entry', to_jsonb(j),
                   'lines', (SELECT jsonb_agg(to_jsonb(l) ORDER BY id) FROM journal_entry_lines l WHERE journal_entry_id = j.id))
                 FROM journal_entries j WHERE id = :id"""
    before = await scalar(w.session, journal, id=entry_id)
    receipt = await w.finalize((await w.snapshot())["token"], mirrors=[{**MIRRORS[0], "reuse_cash_account_id": cash_id}, MIRRORS[1]])
    assert receipt["superseded"][0]["id"] == str(sibling)
    assert await scalar(w.session, journal, id=entry_id) == before
    state = await w.state()
    assert subset(
      state["transactions"][0], {"id": str(tx_id), "cash_account_id": cash_id, "bank_connection_id": str(w.connection_id), "journal_entry_id": str(entry_id)}
    )
    assert subset(by(state["cash"], "id", cash_id), {"is_primary": True, "bank_connection_id": str(w.connection_id)})

  @pytest.mark.parametrize("explicit", [False, True])
  async def test_carries_a_donor_scope_while_respecting_an_explicit_own_scope(self, w: World, explicit: bool) -> None:
    own = {**ACCOUNTS[0], "dedup_scope": "own-scope"} if explicit else {k: v for k, v in ACCOUNTS[0].items() if k != "dedup_scope"}
    await w.reconnect([own])
    await w.sibling(accounts=[{**ACCOUNTS[0], "dedup_scope": "donor-scope"}])
    receipt = await w.finalize((await w.snapshot())["token"])
    assert receipt["accounts"][0]["dedup_scope"] == ("own-scope" if explicit else "donor-scope")

  async def test_refuses_a_reuse_claim_from_a_live_sibling_that_supersession_did_not_release(self, w: World) -> None:
    sibling = await w.sibling(provider="lunar-se", bank="Other bank", status="active", accounts=[ACCOUNTS[0]])
    id_ = await w.cash("1930", "callback-a", "SEK", IBAN, sibling)
    await w.assert_rollback((await w.snapshot())["token"], "PT409", mirrors=[{**MIRRORS[0], "reuse_cash_account_id": id_}, MIRRORS[1]])

  async def test_refuses_a_session_with_a_committed_provider_revocation_claim(self, w: World) -> None:
    await claim_bank_session_revocation(w.session, "enablebanking", w.new_session)
    await w.assert_rollback((await w.snapshot())["token"], "PT409")


# ── Coordination: two connections that really commit ──────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "bank_callback_finalization") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  async with scratch_engine_for(scratch_url, "test_bank_callback_finalization") as engine:
    yield engine


async def committed_world(engine: AsyncEngine) -> World:
  async with AsyncSession(engine, expire_on_commit=False) as seed:
    world = await set_up(seed)
    await seed.commit()
  return world


class TestCallbackWriterCoordination:
  async def test_waits_for_an_earlier_configuration_writer_then_rejects_its_stale_preparation(self, scratch_engine: AsyncEngine) -> None:
    base = await committed_world(scratch_engine)
    async with AsyncSession(scratch_engine, expire_on_commit=False) as client, AsyncSession(scratch_engine, expire_on_commit=False) as other:
      expected = (await base.on(client).snapshot())["token"]
      await client.commit()
      await base.on(client).sql("UPDATE bank_connections SET oauth_state = :s WHERE id = :id", s=str(uuid4()), id=base.connection_id)
      await statement_timeout(other, "8s")
      pid = await backend_pid(other)
      pending = asyncio.create_task(base.on(other).finalize(expected))
      await wait_blocked(scratch_engine, pid)
      await client.commit()
      assert (await pending_refusal(pending)).code == "PT409"
      await other.rollback()

  async def test_prevents_a_competing_row_writer_from_changing_the_callback_while_finalization_owns_the_company(self, scratch_engine: AsyncEngine) -> None:
    base = await committed_world(scratch_engine)
    async with AsyncSession(scratch_engine, expire_on_commit=False) as client, AsyncSession(scratch_engine, expire_on_commit=False) as other:
      expected = (await base.on(client).snapshot())["token"]
      await client.commit()
      await client.execute(text("SELECT public.lock_cash_account_company(:c)"), {"c": base.owner.company_id})
      await statement_timeout(other, "3s")
      write = other.execute(text("UPDATE bank_connections SET oauth_state = :s WHERE id = :id"), {"s": str(uuid4()), "id": base.connection_id})
      assert (await pending_refusal(write)).code == "PT409"
      await other.rollback()
      assert (await base.on(client).finalize(expected))["connection"]["id"] == str(base.connection_id)
      await client.rollback()
