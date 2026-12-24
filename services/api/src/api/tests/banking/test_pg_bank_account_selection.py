"""Port of tests/pg/bank-account-selection.pg.test.ts (42): the read_bank_configuration and save_bank_account_selection
RPCs (api.cash_accounts.configuration), the promotion they run, and the kept configuration-writer guard.

Caller roles become session contexts (pg_world). Not here: the `anon` row of "denies %s writes" (no anonymous database
caller, PLAN 4.1 step 4; DECISIONS banking.tests.01). "allows authenticated company creation to seed its default cash
account" calls tenancy's port of create_company_with_owner as the signed-in user. The five coordination cases run on a
scratch database of this module's own.
"""

import asyncio
import inspect
import json
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.cash_accounts.configuration import read_bank_configuration_rpc, save_bank_account_selection_rpc
from api.companies.create_company import create_company_with_owner
from api.tests.banking.pg_world import (
  as_service,
  as_user,
  backend_pid,
  pending_refusal,
  refusal,
  rows,
  scalar,
  scratch_engine_for,
  statement_timeout,
  subset,
  wait_blocked,
)
from api.tests.fixtures.pg import Line, Seeded, insert_company_member, insert_posted_journal_entry, insert_user, seed_company
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio

ACCOUNTS: list[dict[str, Any]] = [
  {"uid": "selection-a", "currency": "SEK", "iban": "SE0000000000000000000041", "enabled": True, "ledger_account": "1930"},
  {"uid": "selection-b", "currency": "EUR", "iban": "SE0000000000000000000042", "enabled": True, "ledger_account": "1932"},
]
SELECTION: list[dict[str, Any]] = [{"uid": a["uid"], "currency": a["currency"], "ledger_account": a["ledger_account"], "enabled": True} for a in ACCOUNTS]
CHARTS: list[dict[str, Any]] = [
  {
    "account_number": a["ledger_account"],
    "account_name": f"Bank {a['currency']}",
    "account_class": 1,
    "account_group": "19",
    "account_type": "asset",
    "normal_balance": "debit",
  }
  for a in SELECTION
]

STATE = """SELECT jsonb_build_object(
  'connections', (SELECT jsonb_agg(to_jsonb(b) ORDER BY id) FROM bank_connections b WHERE company_id = :c),
  'cash', (SELECT jsonb_agg(to_jsonb(c) ORDER BY id) FROM cash_accounts c WHERE company_id = :c),
  'chart', (SELECT jsonb_agg(to_jsonb(c) ORDER BY account_number) FROM chart_of_accounts c WHERE company_id = :c))"""


@dataclass(frozen=True, slots=True)
class World:
  session: AsyncSession
  owner: Seeded
  voucher_id: UUID
  connection_id: UUID

  def on(self, session: AsyncSession) -> "World":
    return replace(self, session=session)

  async def snapshot(self) -> dict[str, Any]:
    return await read_bank_configuration_rpc(self.session, self.owner.company_id, self.connection_id)

  async def token(self) -> str:
    return (await self.snapshot())["token"]

  async def save(self, token: str, selections: Any = None, chart: Any = None, actor: UUID | None = None, **initial_sync: Any) -> dict[str, Any]:
    return await save_bank_account_selection_rpc(
      self.session,
      self.owner.company_id,
      actor or self.owner.user_id,
      self.connection_id,
      token,
      json.loads(json.dumps(SELECTION if selections is None else selections)),
      json.loads(json.dumps(CHARTS if chart is None else chart)),
      **initial_sync,
    )

  async def state(self) -> dict[str, Any]:
    return await scalar(self.session, STATE, c=self.owner.company_id)

  async def sql(self, statement: str, **params: Any) -> None:
    await self.session.execute(text(statement), params)

  async def connection(self, accounts: list[Any], session_id: str = "other-session", status: str = "active") -> UUID:
    id_ = uuid4()
    await self.sql(
      """INSERT INTO bank_connections(id, company_id, user_id, session_id, status, accounts_data)
         VALUES (:id, :c, :u, :s, :st, CAST(:a AS jsonb))""",
      id=id_,
      c=self.owner.company_id,
      u=self.owner.user_id,
      s=session_id,
      st=status,
      a=json.dumps(accounts),
    )
    return id_

  async def rows(self) -> list[dict[str, Any]]:
    return await rows(
      self.session,
      """SELECT id::text, ledger_account, external_uid, bank_connection_id::text, is_primary
           FROM cash_accounts WHERE company_id = :c ORDER BY external_uid NULLS LAST, ledger_account""",
      c=self.owner.company_id,
    )

  async def transaction_on(self, cash_account_id: str, journal_entry_id: UUID | None = None) -> str:
    id_ = uuid4()
    await self.sql(
      """INSERT INTO transactions(id, company_id, user_id, date, amount, currency, description, cash_account_id, journal_entry_id)
         VALUES (:id, :c, :u, '2026-01-02', -25, 'SEK', 'Ledger change fixture', :cash, :je)""",
      id=id_,
      c=self.owner.company_id,
      u=self.owner.user_id,
      cash=cash_account_id,
      je=journal_entry_id,
    )
    return str(id_)

  async def transactions_of(self, cash_account_id: str) -> list[str]:
    found = await rows(
      self.session,
      "SELECT id::text FROM transactions WHERE company_id = :c AND cash_account_id = :cash ORDER BY id",
      c=self.owner.company_id,
      cash=cash_account_id,
    )
    return sorted(r["id"] for r in found)

  async def count_cash(self) -> int:
    return await scalar(self.session, "SELECT count(*) FROM cash_accounts WHERE company_id = :c", c=self.owner.company_id)


async def seed_owner(session: AsyncSession) -> tuple[Seeded, UUID]:
  owner = await seed_company(session)
  voucher = await insert_posted_journal_entry(session, owner, voucher_number=0, entry_date=date(2026, 1, 2), lines=[Line("1931", 0, 25), Line("2999", 25, 0)])
  return owner, voucher


async def set_up(session: AsyncSession, owner: Seeded, voucher: UUID) -> World:
  w = World(session, owner, voucher, uuid4())
  await w.sql(
    """INSERT INTO bank_connections(id, company_id, user_id, session_id, status, accounts_data)
       VALUES (:id, :c, :u, 'selection-session', 'pending_selection', CAST(:a AS jsonb))""",
    id=w.connection_id,
    c=owner.company_id,
    u=owner.user_id,
    a=json.dumps(ACCOUNTS),
  )
  return w


@pytest_asyncio.fixture
async def w(session: AsyncSession) -> World:
  owner, voucher = await seed_owner(session)
  return await set_up(session, owner, voucher)


class TestAtomicAccountSelection:
  @pytest.mark.parametrize("role", ["authenticated", "service_role"])
  async def test_saves_chart_active_status_and_both_mirrors(self, w: World, role: str) -> None:
    if role == "service_role":
      await as_service(w.session)
    else:
      await as_user(w.session, w.owner.user_id, w.owner.company_id)
    result = await w.save(await w.token())
    assert subset(result, {"status": "active", "accounts": ACCOUNTS})
    assert len(result["mirrors"]) == 2 and all(m["moved"] == 0 for m in result["mirrors"])
    cash = await rows(
      w.session,
      "SELECT ledger_account, currency, external_uid, bank_connection_id FROM cash_accounts WHERE company_id = :c ORDER BY ledger_account",
      c=w.owner.company_id,
    )
    assert cash == [
      {"ledger_account": a["ledger_account"], "currency": a["currency"], "external_uid": a["uid"], "bank_connection_id": w.connection_id} for a in ACCOUNTS
    ]
    chart = await rows(w.session, "SELECT account_number FROM chart_of_accounts WHERE company_id = :c ORDER BY account_number", c=w.owner.company_id)
    assert chart == [{"account_number": "1930"}, {"account_number": "1932"}]

  async def test_retains_newer_balance_history_dedup_and_cursor_observations_while_applying_the_selection(self, w: World) -> None:
    token = await w.token()
    await w.sql(
      """UPDATE bank_connections SET accounts_data = jsonb_set(accounts_data, '{0}', accounts_data->0 || CAST(:patch AS jsonb)),
           last_synced_at = '2026-09-21T12:00:00Z' WHERE id = :id""",
      id=w.connection_id,
      patch='{"balance":987.65,"balance_updated_at":"2026-09-21T12:00:00Z","dedup_scope":"current-scope","accepted_history_days":30}',
    )
    assert await w.token() == token
    result = await w.save(token, [{**a, "balance": -1, "iban": "FORGED", "dedup_scope": "obsolete"} for a in SELECTION])
    assert subset(result["accounts"][0], {**ACCOUNTS[0], "balance": 987.65, "accepted_history_days": 30, "dedup_scope": "current-scope"})
    balance = await scalar(w.session, "SELECT balance FROM cash_accounts WHERE company_id = :c AND ledger_account = '1930'", c=w.owner.company_id)
    assert balance == Decimal("987.65")

  async def test_rolls_back_the_first_mirror_chart_and_status_when_the_second_mirror_fails(self, w: World) -> None:
    await w.sql(
      """UPDATE bank_connections SET accounts_data = jsonb_set(accounts_data, '{1}', accounts_data->1 || CAST(:patch AS jsonb)) WHERE id = :id""",
      id=w.connection_id,
      patch='{"balance":"invalid-number","balance_updated_at":"2026-09-21T12:00:00Z"}',
    )
    before = await w.state()
    token = await w.token()
    assert (await refusal(w.session, w.save(token))).code == "22P02"
    assert await w.state() == before

  @pytest.mark.parametrize("change", ["session", "status", "cash-row", "selection"])
  async def test_refuses_a_stale_snapshot_without_writes(self, w: World, change: str) -> None:
    token = await w.token()
    if change == "session":
      await w.sql("UPDATE bank_connections SET session_id = 'renewed-session' WHERE id = :id", id=w.connection_id)
    if change == "status":
      await w.sql("UPDATE bank_connections SET status = 'revoked' WHERE id = :id", id=w.connection_id)
    if change == "selection":
      await w.sql("UPDATE bank_connections SET accounts_data = jsonb_set(accounts_data, '{0,enabled}', 'false') WHERE id = :id", id=w.connection_id)
    if change == "cash-row":
      await w.sql("INSERT INTO cash_accounts(company_id, ledger_account, currency) VALUES (:c, '1939', 'SEK')", c=w.owner.company_id)
    before = await w.state()
    refused = await refusal(w.session, w.save(token))
    assert (refused.code, refused.message) == ("PT409", "BANK_CONFIGURATION_CHANGED")
    assert await w.state() == before

  @pytest.mark.parametrize(
    ("invalid", "code"),
    [
      ([SELECTION[0]], "22023"),
      ([SELECTION[0], {**SELECTION[1], "uid": "unknown"}], "22023"),
      ([SELECTION[0], SELECTION[0]], "22023"),
      ([SELECTION[0], {**SELECTION[1], "ledger_account": "2440"}], "22023"),
      ([SELECTION[0], {"uid": "selection-b", "enabled": True}], "22023"),
      ([SELECTION[0], {**SELECTION[1], "enabled": "true"}], "22023"),
      ([SELECTION[0], {**SELECTION[1], "ledger_account": "1930"}], "23514"),
      ([{**a, "enabled": False} for a in SELECTION], "23514"),
    ],
    ids=[
      "missing account",
      "unknown account",
      "duplicate uid",
      "non-bank ledger",
      "missing ledger",
      "non-boolean flag",
      "duplicate ledger",
      "none enabled",
    ],
  )
  async def test_refuses(self, w: World, invalid: list[Any], code: str) -> None:
    assert (await refusal(w.session, w.save(await w.token(), invalid))).code == code

  async def test_keeps_an_unchecked_never_mirrored_account_without_a_ledger_or_chart_row(self, w: World) -> None:
    result = await w.save(await w.token(), [SELECTION[0], {"uid": "selection-b", "enabled": False}], [CHARTS[0]])
    assert subset(result["accounts"][1], {"uid": "selection-b", "enabled": False})
    assert "ledger_account" not in result["accounts"][1]
    assert len(result["mirrors"]) == 1
    assert await w.count_cash() == 1

  async def test_refuses_unrelated_injected_chart_accounts(self, w: World) -> None:
    refused = await refusal(w.session, w.save(await w.token(), SELECTION, [*CHARTS, {**CHARTS[0], "account_number": "1939"}]))
    assert (refused.code, refused.message) == ("22023", "BANK_SELECTION_CHART_INVALID")

  async def test_disables_an_existing_mirror_while_preserving_its_ledger_and_re_enables_it_on_a_later_save(self, w: World) -> None:
    await w.save(await w.token())
    disabled = [SELECTION[0], {**SELECTION[1], "enabled": False}]
    assert subset((await w.save(await w.token(), disabled))["accounts"][1], {"enabled": False, "ledger_account": "1932"})
    enabled = "SELECT enabled FROM cash_accounts WHERE company_id = :c AND ledger_account = '1932'"
    assert await scalar(w.session, enabled, c=w.owner.company_id) is False
    await w.save(await w.token())
    assert await scalar(w.session, enabled, c=w.owner.company_id) is True

  async def test_clears_takeover_flags_only_for_enabled_accounts(self, w: World) -> None:
    flagged = [
      {**a, "claimed_by_company_id": str(uuid4()), "claimed_by_company_name": "Other company", "deselected_elsewhere": True, "mirror_card_account": True}
      for a in ACCOUNTS
    ]
    await w.sql("UPDATE bank_connections SET accounts_data = CAST(:a AS jsonb) WHERE id = :id", a=json.dumps(flagged), id=w.connection_id)
    result = await w.save(await w.token(), [SELECTION[0], {**SELECTION[1], "enabled": False}])
    assert result["accounts"][0] == ACCOUNTS[0]
    assert result["accounts"][1] == {**flagged[1], "enabled": False}

  async def test_preserves_an_existing_custom_chart_name(self, w: World) -> None:
    await w.save(await w.token())
    await w.sql("UPDATE chart_of_accounts SET account_name = 'My bank' WHERE company_id = :c AND account_number = '1930'", c=w.owner.company_id)
    await w.save(await w.token())
    name = await scalar(w.session, "SELECT account_name FROM chart_of_accounts WHERE company_id = :c AND account_number = '1930'", c=w.owner.company_id)
    assert name == "My bank"

  async def test_refuses_a_ledger_held_by_a_manual_row_of_another_physical_account_and_rolls_back_every_step(self, w: World) -> None:
    # Equal currencies are insufficient evidence that two accounts are the same physical account, so the manual row is
    # neither adopted nor moved.
    await w.save(await w.token())
    await w.sql(
      "INSERT INTO cash_accounts(company_id, ledger_account, currency, iban, source) VALUES (:c, '1931', 'SEK', 'SE0000000000000000000049', 'manual')",
      c=w.owner.company_id,
    )
    before = await w.state()
    token = await w.token()
    refused = await refusal(
      w.session, w.save(token, [{**SELECTION[0], "ledger_account": "1931"}, SELECTION[1]], [{**CHARTS[0], "account_number": "1931"}, CHARTS[1]])
    )
    assert (refused.code, refused.message) == ("23514", "CASH_ACCOUNT_KEEPER_IDENTITY_CONFLICT")
    assert await w.state() == before

  @pytest.mark.parametrize("kind", ["viewer", "foreign-user", "forged-actor"])
  async def test_denies_writes(self, w: World, kind: str) -> None:
    token = await w.token()
    if kind == "viewer":
      await w.sql("UPDATE company_members SET role = 'viewer' WHERE company_id = :c", c=w.owner.company_id)
    await as_user(w.session, await insert_user(w.session) if kind == "foreign-user" else w.owner.user_id)
    refused = await refusal(w.session, w.save(token, actor=uuid4() if kind == "forged-actor" else None))
    assert refused.code == "42501"

  async def test_returns_a_scoped_not_found_for_an_absent_connection(self, w: World) -> None:
    absent = replace(w, connection_id=uuid4())
    assert (await refusal(w.session, absent.snapshot())).code == "P0002"

  async def test_allows_authenticated_company_creation_to_seed_its_default_cash_account(self, w: World) -> None:
    await as_user(w.session, w.owner.user_id)
    company_id = await create_company_with_owner(w.session, w.owner.user_id, "Selection seed regression", "aktiebolag", False, None)
    assert await rows(w.session, "SELECT ledger_account FROM cash_accounts WHERE company_id = :c", c=company_id) == [{"ledger_account": "1930"}]


# A cash account row IS the bank account (connection + uid). Renumbering the BAS account it books to changes
# ledger_account on that row in place; the row id, its transactions and its primary flag stay with the bank account.
def at(a: str, b: str) -> list[dict[str, Any]]:
  return [{**SELECTION[0], "ledger_account": a}, {**SELECTION[1], "ledger_account": b}]


def charts_for(*ledgers: str) -> list[dict[str, Any]]:
  return [{**CHARTS[0], "account_number": ledger} for ledger in ledgers]


def row(id_: str, ledger: str, uid: str, connection_id: UUID, primary: bool) -> dict[str, Any]:
  return {"id": id_, "ledger_account": ledger, "external_uid": uid, "bank_connection_id": str(connection_id), "is_primary": primary}


class TestLedgerChangesKeepTheBankAccountRow:
  async def test_moves_a_chain_in_one_save(self, w: World) -> None:
    await w.save(await w.token(), at("1931", "1935"), charts_for("1931", "1935"))
    ra, rb = await w.rows()
    assert [ra["ledger_account"], rb["ledger_account"]] == ["1931", "1935"]
    await w.sql("UPDATE cash_accounts SET is_primary = true WHERE id = :id", id=ra["id"])
    a_history = sorted([await w.transaction_on(ra["id"], w.voucher_id), await w.transaction_on(ra["id"])])
    b_history = [await w.transaction_on(rb["id"])]

    result = await w.save(await w.token(), at("1930", "1931"), charts_for("1930", "1931"))

    assert subset(result["accounts"], [{"uid": "selection-a", "ledger_account": "1930"}, {"uid": "selection-b", "ledger_account": "1931"}])
    assert result["mirrors"] == [{"cashAccountId": ra["id"], "moved": 0, "retired": []}, {"cashAccountId": rb["id"], "moved": 0, "retired": []}]
    assert await w.rows() == [
      row(ra["id"], "1930", "selection-a", w.connection_id, True),
      row(rb["id"], "1931", "selection-b", w.connection_id, False),
    ]
    assert await w.transactions_of(ra["id"]) == a_history
    assert await w.transactions_of(rb["id"]) == b_history

  async def test_swaps_two_accounts_in_one_save_and_keeps_both_rows_and_histories(self, w: World) -> None:
    await w.sql("UPDATE bank_connections SET accounts_data = jsonb_set(accounts_data, '{1,currency}', '\"SEK\"') WHERE id = :id", id=w.connection_id)
    await w.save(await w.token())
    ra, rb = await w.rows()
    assert [ra["ledger_account"], rb["ledger_account"]] == ["1930", "1932"]
    a_history = [await w.transaction_on(ra["id"])]
    b_history = sorted([await w.transaction_on(rb["id"]), await w.transaction_on(rb["id"])])

    await w.save(await w.token(), at("1932", "1930"))

    assert await w.rows() == [
      row(ra["id"], "1932", "selection-a", w.connection_id, False),
      row(rb["id"], "1930", "selection-b", w.connection_id, False),
    ]
    assert await w.transactions_of(ra["id"]) == a_history
    assert await w.transactions_of(rb["id"]) == b_history
    # No parked placeholder survives the swap.
    assert await w.count_cash() == 2

  async def test_still_lets_an_unchecked_row_of_another_connection_yield_its_ledger_to_the_same_physical_account(self, w: World) -> None:
    other_id = await w.connection([{**ACCOUNTS[0], "uid": "stale-a", "enabled": False}])
    stale_row = str(
      await scalar(
        w.session,
        """INSERT INTO cash_accounts(company_id, bank_connection_id, external_uid, ledger_account, currency, iban, enabled)
           VALUES (:c, :b, 'stale-a', '1930', 'SEK', :iban, false) RETURNING id""",
        c=w.owner.company_id,
        b=other_id,
        iban=ACCOUNTS[0]["iban"],
      )
    )
    history = [await w.transaction_on(stale_row)]

    await w.save(await w.token())

    adopted = await rows(
      w.session,
      "SELECT id::text, bank_connection_id::text, external_uid, ledger_account FROM cash_accounts WHERE company_id = :c AND ledger_account = '1930'",
      c=w.owner.company_id,
    )
    assert adopted == [{"id": stale_row, "bank_connection_id": str(w.connection_id), "external_uid": "selection-a", "ledger_account": "1930"}]
    assert await w.transactions_of(stale_row) == history

  async def test_refuses_a_ledger_synced_by_another_connection_and_never_re_points_its_row(self, w: World) -> None:
    await w.save(await w.token(), at("1931", "1935"), charts_for("1931", "1935"))
    other_id = await w.connection([{"uid": "foreign-a", "currency": "SEK", "iban": "SE0000000000000000000048", "enabled": True, "ledger_account": "1930"}])
    await w.sql(
      """INSERT INTO cash_accounts(company_id, bank_connection_id, external_uid, ledger_account, currency, iban, enabled)
         VALUES (:c, :b, 'foreign-a', '1930', 'SEK', 'SE0000000000000000000048', true)""",
      c=w.owner.company_id,
      b=other_id,
    )
    before = await w.state()
    token = await w.token()
    refused = await refusal(w.session, w.save(token, at("1930", "1931"), charts_for("1930", "1931")))
    assert (refused.code, refused.message) == ("23514", "CASH_ACCOUNT_KEEPER_IDENTITY_CONFLICT")
    assert await w.state() == before


# crm#224: the connect mirrored every account of the consent, an unchecked one onto 1930 and the synced one onto
# 1940. Moving the synced account to 1930 takes the ledger from the unchecked account of another IBAN: its unused row
# goes instead of staying, detached, on 1930.
B: dict[str, Any] = {"uid": "selection-b", "currency": "SEK"}


def take_over(ledger: str) -> list[dict[str, Any]]:
  """What PATCH /accounts sends once the unchecked account yielded: no ledger for it."""
  return [{"uid": "selection-a", "currency": "SEK", "enabled": False}, {**B, "enabled": True, "ledger_account": ledger}]


async def mirror_unchecked_on(w: World, a_ledger: str, b_ledger: str) -> tuple[dict[str, Any], dict[str, Any]]:
  await w.sql("UPDATE bank_connections SET accounts_data = jsonb_set(accounts_data, '{1,currency}', '\"SEK\"') WHERE id = :id", id=w.connection_id)

  def both(a_enabled: bool) -> list[dict[str, Any]]:
    return [{**SELECTION[0], "ledger_account": a_ledger, "enabled": a_enabled}, {**B, "enabled": True, "ledger_account": b_ledger}]

  await w.save(await w.token(), both(True), charts_for(a_ledger, b_ledger))
  await w.save(await w.token(), both(False), charts_for(a_ledger, b_ledger))
  ra, rb = await w.rows()
  assert [ra["ledger_account"], rb["ledger_account"]] == [a_ledger, b_ledger]
  return ra, rb


class TestAnUncheckedAccountOfAnotherPhysicalAccountYieldsItsLedger:
  async def test_moves_the_synced_account_onto_the_ledger_with_its_history_and_primary_flag_and_deletes_the_unused_row(self, w: World) -> None:
    ra, rb = await mirror_unchecked_on(w, "1930", "1940")
    await w.sql("UPDATE cash_accounts SET is_primary = true WHERE id = :id", id=rb["id"])
    history = sorted([await w.transaction_on(rb["id"]), await w.transaction_on(rb["id"])])

    result = await w.save(await w.token(), take_over("1930"), charts_for("1930"))

    assert subset(result["accounts"][0], {"uid": "selection-a", "enabled": False})
    assert "ledger_account" not in result["accounts"][0]
    assert subset(result["accounts"][1], {"uid": "selection-b", "enabled": True, "ledger_account": "1930"})
    assert result["mirrors"] == [{"cashAccountId": rb["id"], "moved": 0, "retired": []}]
    assert result["yielded"] == [{"id": ra["id"], "ledger_account": "1930", "bank_connection_id": str(w.connection_id), "is_primary": False}]
    assert await w.rows() == [row(rb["id"], "1930", "selection-b", w.connection_id, True)]
    assert await w.transactions_of(rb["id"]) == history

  # Not a yield: the unchecked account asks for a ledger of its own in the same save (PATCH /accounts passes an
  # uncontested mapping through), so the move step relocates its row, as before this change.
  @pytest.mark.parametrize("with_history", [True, False])
  async def test_moves_an_unchecked_account_that_asks_for_its_own_ledger_in_place(self, w: World, with_history: bool) -> None:
    ra, rb = await mirror_unchecked_on(w, "1930", "1940")
    history = [await w.transaction_on(ra["id"])] if with_history else []

    result = await w.save(
      await w.token(),
      [{**SELECTION[0], "ledger_account": "1937", "enabled": False}, {**B, "enabled": True, "ledger_account": "1930"}],
      charts_for("1937", "1930"),
    )

    assert result["yielded"] == []
    assert await w.rows() == [
      row(ra["id"], "1937", "selection-a", w.connection_id, False),
      row(rb["id"], "1930", "selection-b", w.connection_id, False),
    ]
    assert await w.transactions_of(ra["id"]) == history

  async def test_hands_the_primary_flag_of_the_deleted_row_to_the_account_that_takes_its_ledger_posted_lines_on_it_or_not(self, w: World) -> None:
    # voucher_id has posted lines on 1931. They stay; the synced account continues the ledger.
    ra, rb = await mirror_unchecked_on(w, "1931", "1935")
    await w.sql("UPDATE cash_accounts SET is_primary = true WHERE id = :id", id=ra["id"])

    await w.save(await w.token(), take_over("1931"), charts_for("1931"))

    assert await w.rows() == [row(rb["id"], "1931", "selection-b", w.connection_id, True)]

  @pytest.mark.parametrize("kind", ["a transaction", "invoice payee details"])
  async def test_refuses_the_save_and_rolls_back_when_the_unchecked_row_has(self, w: World, kind: str) -> None:
    ra, _ = await mirror_unchecked_on(w, "1930", "1940")
    if kind == "a transaction":
      await w.transaction_on(ra["id"])
    else:
      await w.sql("UPDATE cash_accounts SET bankgiro = '123-4567' WHERE id = :id", id=ra["id"])
    before = await w.state()
    token = await w.token()
    refused = await refusal(w.session, w.save(token, take_over("1930"), charts_for("1930")))
    assert (refused.code, refused.message) == ("23514", "BANK_SELECTION_YIELD_HAS_HISTORY")
    assert await w.state() == before

  async def test_hands_the_ledger_over_once_the_refused_account_got_another_ledger_first_as_the_refusal_advises(self, w: World) -> None:
    ra, rb = await mirror_unchecked_on(w, "1930", "1940")
    history = [await w.transaction_on(ra["id"])]

    def a(enabled: bool) -> dict[str, Any]:
      return {**SELECTION[0], "ledger_account": "1937", "enabled": enabled}

    await w.save(await w.token(), [a(True), {**B, "enabled": True, "ledger_account": "1940"}], charts_for("1937", "1940"))
    await w.save(await w.token(), [a(False), {**B, "enabled": True, "ledger_account": "1930"}], charts_for("1937", "1930"))

    assert await w.rows() == [
      row(ra["id"], "1937", "selection-a", w.connection_id, False),
      row(rb["id"], "1930", "selection-b", w.connection_id, False),
    ]
    assert await w.transactions_of(ra["id"]) == history

  async def test_deletes_an_unused_unchecked_row_of_another_connection_with_another_iban(self, w: World) -> None:
    iban = "SE0000000000000000000047"
    other_id = await w.connection([{"uid": "other-a", "currency": "SEK", "iban": iban, "enabled": False, "ledger_account": "1930"}])
    other_row = str(
      await scalar(
        w.session,
        """INSERT INTO cash_accounts(company_id, bank_connection_id, external_uid, ledger_account, currency, iban, enabled)
           VALUES (:c, :b, 'other-a', '1930', 'SEK', :iban, false) RETURNING id""",
        c=w.owner.company_id,
        b=other_id,
        iban=iban,
      )
    )

    result = await w.save(await w.token())

    assert result["yielded"] == [{"id": other_row, "ledger_account": "1930", "bank_connection_id": str(other_id), "is_primary": False}]
    assert await rows(w.session, "SELECT id FROM cash_accounts WHERE id = :id", id=other_row) == []
    held = await rows(
      w.session,
      "SELECT bank_connection_id, external_uid, iban FROM cash_accounts WHERE company_id = :c AND ledger_account = '1930'",
      c=w.owner.company_id,
    )
    assert held == [{"bank_connection_id": w.connection_id, "external_uid": "selection-a", "iban": ACCOUNTS[0]["iban"]}]


# crm#1021: a bank account was allocated 1931 next to the seeded 1930 row (an allocator rule fixed since, crm#129), and
# both rows were reconciled before the user moved the account to 1930, where the imported history is. The move adopts the
# 1930 row and retires the account's own row. Sign-offs are append-only history and stay where they are.
MOVE_B: dict[str, Any] = {**SELECTION[1]}
CARRIED: dict[str, Any] = {
  "invoice_payee": True,
  "payee_iban": ACCOUNTS[0]["iban"],
  "bank_name": "Testbanken",
  "clearing_number": "1234",
  "account_number": "5678901",
  "bic": "TESTSESS",
}
CLEARED: dict[str, Any] = {**dict.fromkeys(CARRIED), "invoice_payee": False}


@dataclass(frozen=True, slots=True)
class MoveWorld(World):
  async def move(self, ledger: str) -> dict[str, Any]:
    return await self.save(await self.token(), *move_to(ledger))

  async def seeded_row(self, iban: str | None = None) -> str:
    return str(
      await scalar(
        self.session,
        """INSERT INTO cash_accounts(company_id, ledger_account, currency, iban, name, is_primary, source)
           VALUES (:c, '1930', 'SEK', :iban, 'Företagskonto (SEK)', true, 'manual') RETURNING id""",
        c=self.owner.company_id,
        iban=iban,
      )
    )

  async def on_own_ledger(self) -> str:
    await self.move("1931")
    own = next(r for r in await self.rows() if r["external_uid"] == "selection-a")
    assert subset(own, {"ledger_account": "1931", "bank_connection_id": str(self.connection_id)})
    return own["id"]

  async def sign_off(self, cash_account_id: str) -> str:
    id_ = uuid4()
    await self.sql(
      """INSERT INTO account_reconciliations(id, company_id, account_key, through_date, signed_by)
         VALUES (:id, :c, :key, '2026-09-30', :u)""",
      id=id_,
      c=self.owner.company_id,
      key=f"bank:{cash_account_id}",
      u=self.owner.user_id,
    )
    return str(id_)

  async def sign_offs(self) -> list[dict[str, Any]]:
    return await rows(
      self.session,
      "SELECT id::text, account_key, through_date::text, reopened_at FROM account_reconciliations WHERE company_id = :c ORDER BY id",
      c=self.owner.company_id,
    )

  async def refused_move(self, actor: UUID | None = None) -> tuple[str | None, str, dict[str, Any]]:
    """The refusal of moving the account to 1930, which left nothing behind."""
    before = await self.state()
    token = await self.token()
    if actor is not None:
      await as_user(self.session, actor, self.owner.company_id)
    refused = await refusal(self.session, self.save(token, *move_to("1930"), actor))
    if actor is not None:
      await as_service(self.session)
    assert await self.state() == before
    return refused.code, refused.message, json.loads(refused.detail or "{}")

  async def payee_on(self, cash_account_id: str) -> None:
    await self.sql(
      """UPDATE cash_accounts SET invoice_payee = true, payee_iban = :iban, bank_name = 'Testbanken', clearing_number = '1234',
           account_number = '5678901', bic = 'TESTSESS' WHERE id = :id""",
      id=cash_account_id,
      iban=ACCOUNTS[0]["iban"],
    )
    await self.sql(
      "INSERT INTO invoice_payee_defaults(company_id, currency, cash_account_id) VALUES (:c, 'SEK', :id)", c=self.owner.company_id, id=cash_account_id
    )

  async def payee_of(self, cash_account_id: str) -> dict[str, Any]:
    [found] = await rows(self.session, f"SELECT {', '.join(CARRIED)} FROM cash_accounts WHERE id = :id", id=cash_account_id)
    return found

  async def defaults(self) -> list[dict[str, Any]]:
    return await rows(self.session, "SELECT currency, cash_account_id::text FROM invoice_payee_defaults WHERE company_id = :c", c=self.owner.company_id)


def move_to(ledger: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
  return [{**SELECTION[0], "ledger_account": ledger}, MOVE_B], charts_for(ledger, MOVE_B["ledger_account"])


@pytest_asyncio.fixture
async def m(w: World) -> MoveWorld:
  # The imported history on 1930: posted lines the move must leave alone.
  await insert_posted_journal_entry(w.session, w.owner, voucher_number=0, entry_date=date(2026, 1, 3), lines=[Line("1930", 500, 0), Line("2999", 0, 500)])
  return MoveWorld(w.session, w.owner, w.voucher_id, w.connection_id)


class TestMovingAnAccountOntoTheLedgerAManualOrReleasedRowHolds:
  async def test_adopts_the_seeded_1930_row_takes_the_account_history_along_and_keeps_both_sign_offs(self, m: MoveWorld) -> None:
    seeded = await m.seeded_row()
    own = await m.on_own_ledger()
    history = sorted([await m.transaction_on(own), await m.transaction_on(own)])
    # Most of the reported account's rows were ignored as already booked by the import.
    await m.sql("UPDATE transactions SET is_ignored = true WHERE id = :id", id=history[0])
    signed = sorted([await m.sign_off(own), await m.sign_off(seeded)])
    signed_before = await m.sign_offs()

    result = await m.move("1930")

    assert subset(result["accounts"][0], {"uid": "selection-a", "enabled": True, "ledger_account": "1930"})
    assert result["mirrors"][0] == {
      "cashAccountId": seeded,
      "moved": 2,
      "retired": [{"id": own, "ledger_account": "1931", "outcome": "deleted", "moved": 2}],
    }
    rows_after = await m.rows()
    assert rows_after[0] == row(seeded, "1930", "selection-a", m.connection_id, True)
    assert own not in [r["id"] for r in rows_after]
    assert await rows(m.session, "SELECT iban, source FROM cash_accounts WHERE id = :id", id=seeded) == [
      {"iban": ACCOUNTS[0]["iban"], "source": "enable_banking"}
    ]
    assert await m.transactions_of(seeded) == history
    assert await scalar(m.session, "SELECT is_ignored FROM transactions WHERE id = :id", id=history[0]) is True
    # Sign-offs are append-only history: none rewritten, re-keyed or removed.
    assert await m.sign_offs() == signed_before
    assert sorted(s["id"] for s in signed_before) == signed

  async def test_keeps_a_row_with_booked_transactions_on_its_old_ledger_as_a_manual_row_sign_off_included(self, m: MoveWorld) -> None:
    seeded = await m.seeded_row()
    own = await m.on_own_ledger()
    booked = await m.transaction_on(own, m.voucher_id)
    open_ = await m.transaction_on(own)
    await m.sign_off(own)

    result = await m.move("1930")

    assert result["mirrors"][0] == {
      "cashAccountId": seeded,
      "moved": 1,
      "retired": [{"id": own, "ledger_account": "1931", "outcome": "demoted-to-manual", "moved": 1}],
    }
    assert await m.transactions_of(seeded) == [open_]
    assert await m.transactions_of(own) == [booked]
    assert await rows(m.session, "SELECT ledger_account, bank_connection_id, external_uid FROM cash_accounts WHERE id = :id", id=own) == [
      {"ledger_account": "1931", "bank_connection_id": None, "external_uid": None}
    ]

  async def test_moves_an_account_without_an_iban_onto_the_seeded_row_as_well(self, m: MoveWorld) -> None:
    await m.sql("UPDATE bank_connections SET accounts_data = jsonb_set(accounts_data, '{0}', (accounts_data->0) - 'iban') WHERE id = :id", id=m.connection_id)
    seeded = await m.seeded_row()
    own = await m.on_own_ledger()
    history = [await m.transaction_on(own)]
    await m.sign_off(own)

    result = await m.move("1930")

    assert subset(result["mirrors"][0], {"cashAccountId": seeded, "retired": [{"id": own, "outcome": "deleted"}]})
    assert await m.transactions_of(seeded) == history

  async def test_adopts_a_reconciled_row_left_on_a_superseded_connection(self, m: MoveWorld) -> None:
    old_connection = await m.connection([], status="revoked")
    await m.sql("UPDATE bank_connections SET superseded_by = :by WHERE id = :id", by=m.connection_id, id=old_connection)
    released = str(
      await scalar(
        m.session,
        """INSERT INTO cash_accounts(company_id, bank_connection_id, external_uid, ledger_account, currency, iban)
           VALUES (:c, :b, 'old-a', '1930', 'SEK', :iban) RETURNING id""",
        c=m.owner.company_id,
        b=old_connection,
        iban=ACCOUNTS[0]["iban"],
      )
    )
    await m.sign_off(released)
    own = await m.on_own_ledger()
    await m.sign_off(own)

    result = await m.move("1930")

    assert subset(result["mirrors"][0], {"cashAccountId": released, "retired": [{"id": own, "outcome": "deleted"}]})
    assert subset((await m.rows())[0], {"id": released, "ledger_account": "1930", "external_uid": "selection-a", "bank_connection_id": str(m.connection_id)})

  @pytest.mark.parametrize(
    "dependency",
    ["reconciliation-attachment", "invoice-configuration"],
    ids=["a reconciliation attachment", "invoice payee details and the keeper has its own"],
  )
  async def test_refuses_the_move_and_names_the_account_when_its_own_row_has(self, m: MoveWorld, dependency: str) -> None:
    seeded = await m.seeded_row()
    own = await m.on_own_ledger()
    if dependency == "reconciliation-attachment":
      attachment = uuid4()
      await m.sql(
        """INSERT INTO account_reconciliation_attachments(id, company_id, account_key, through_date, uploaded_by, file_name, mime_type,
             size_bytes, storage_bucket, storage_path, sha256)
           VALUES (:id, :c, :key, '2026-09-30', :u, 'statement.pdf', 'application/pdf', 0, 'pg-crm-1021', :path, repeat('a', 64))""",
        id=attachment,
        c=m.owner.company_id,
        key=f"bank:{own}",
        u=m.owner.user_id,
        path=str(attachment),
      )
    else:
      # Two sets of payee details would have to be merged: that stays a person's call.
      await m.sql("UPDATE cash_accounts SET bankgiro = '123-4567' WHERE id = :id", id=own)
      await m.sql("UPDATE cash_accounts SET bankgiro = '765-4321' WHERE id = :id", id=seeded)

    code, message, detail = await m.refused_move()

    assert (code, message) == ("23514", "CASH_ACCOUNT_RETIREMENT_HAS_DEPENDENCIES")
    assert subset(
      detail,
      {
        "ledger_account": "1930",
        "dependencies": [dependency],
        "cash_account": {"id": own, "ledger_account": "1931", "iban_last4": "0041", "currency": "SEK", "connection_live": True},
      },
    )

  async def test_names_the_account_and_its_bank_when_another_live_connection_syncs_the_same_account_onto_the_ledger(self, m: MoveWorld) -> None:
    other_id = await m.connection([{"uid": "twin-a", "currency": "SEK", "iban": ACCOUNTS[0]["iban"], "enabled": True, "ledger_account": "1930"}])
    await m.sql("UPDATE bank_connections SET bank_name = 'Other bank' WHERE id = :id", id=other_id)
    twin = str(
      await scalar(
        m.session,
        """INSERT INTO cash_accounts(company_id, bank_connection_id, external_uid, ledger_account, currency, iban, name)
           VALUES (:c, :b, 'twin-a', '1930', 'SEK', :iban, 'Företagskonto') RETURNING id""",
        c=m.owner.company_id,
        b=other_id,
        iban=ACCOUNTS[0]["iban"],
      )
    )

    code, message, detail = await m.refused_move()

    assert (code, message) == ("23505", "CASH_ACCOUNT_LEDGER_CLAIMED")
    assert subset(
      detail,
      {
        "ledger_account": "1930",
        "cash_account": {"id": twin, "name": "Företagskonto", "bank_name": "Other bank", "iban_last4": "0041", "connection_live": True},
      },
    )

  async def test_names_a_manual_row_of_another_physical_account(self, m: MoveWorld) -> None:
    other = await m.seeded_row("SE0000000000000000000049")
    await m.sql("UPDATE cash_accounts SET name = 'Sparkonto' WHERE id = :id", id=other)

    code, message, detail = await m.refused_move()

    assert (code, message) == ("23514", "CASH_ACCOUNT_KEEPER_IDENTITY_CONFLICT")
    assert subset(detail, {"ledger_account": "1930", "cash_account": {"id": other, "name": "Sparkonto", "iban_last4": "0049", "connection_live": False}})


# crm#1445: connecting the bank made the account's own row the invoice payee (the account's details and the SEK default)
# while its history was on the keeper. Those details describe the account, so they move with it.
class TestThePayeeDetailsOfTheAccountMoveWithIt:
  async def test_carries_the_payee_details_and_the_default_onto_the_keeper_and_retires_the_row(self, m: MoveWorld) -> None:
    seeded = await m.seeded_row()
    own = await m.on_own_ledger()
    await m.payee_on(own)
    # A feed copy of a row the keeper already holds, ignored before the move.
    copy = await m.transaction_on(own)
    await m.sql("UPDATE transactions SET is_ignored = true WHERE id = :id", id=copy)

    result = await m.move("1930")

    assert result["mirrors"][0] == {
      "cashAccountId": seeded,
      "moved": 1,
      "retired": [{"id": own, "ledger_account": "1931", "outcome": "deleted", "moved": 1}],
    }
    assert await m.payee_of(seeded) == CARRIED
    assert await m.defaults() == [{"currency": "SEK", "cash_account_id": seeded}]
    assert await m.transactions_of(seeded) == [copy]

  async def test_leaves_a_row_kept_for_its_booked_history_without_the_payee_details(self, m: MoveWorld) -> None:
    seeded = await m.seeded_row()
    own = await m.on_own_ledger()
    await m.payee_on(own)
    await m.transaction_on(own, m.voucher_id)

    result = await m.move("1930")

    assert subset(result["mirrors"][0], {"cashAccountId": seeded, "retired": [{"id": own, "outcome": "demoted-to-manual"}]})
    assert await m.payee_of(seeded) == CARRIED
    assert await m.payee_of(own) == CLEARED
    assert await m.defaults() == [{"currency": "SEK", "cash_account_id": seeded}]

  async def test_still_refuses_a_member_who_may_not_change_where_invoices_are_paid(self, m: MoveWorld) -> None:
    await m.seeded_row()
    own = await m.on_own_ledger()
    await m.payee_on(own)
    member = await insert_user(m.session)
    await insert_company_member(m.session, m.owner.company_id, member, "member")

    code, message, detail = await m.refused_move(member)

    assert (code, message) == ("23514", "CASH_ACCOUNT_RETIREMENT_HAS_DEPENDENCIES")
    assert subset(detail, {"dependencies": ["invoice-configuration", "invoice-default"], "cash_account": {"id": own}})


class TestTheFirstSyncWindowIsSavedWithTheActivation:
  async def window(self, w: World) -> dict[str, Any]:
    [found] = await rows(
      w.session,
      """SELECT status, initial_sync_requested_from::text AS requested_from, initial_sync_lookback_days AS lookback_days
           FROM bank_connections WHERE id = :id""",
      id=w.connection_id,
    )
    return found

  async def test_writes_the_picked_window_in_the_statement_that_activates_the_connection(self, w: World) -> None:
    await w.save(await w.token(), initial_sync={"requested_from": "2026-01-01", "lookback_days": 180})
    assert await self.window(w) == {"status": "active", "requested_from": "2026-01-01", "lookback_days": 180}

  async def test_still_answers_the_six_argument_call_and_then_saves_no_window(self, w: World) -> None:
    await w.save(await w.token())
    assert await self.window(w) == {"status": "active", "requested_from": None, "lookback_days": None}

  async def test_leaves_the_window_of_an_active_connection_alone_on_a_later_selection_save(self, w: World) -> None:
    await w.save(await w.token(), initial_sync={"requested_from": "2026-01-01", "lookback_days": 180})
    await w.save(await w.token(), initial_sync={"requested_from": "2026-06-01", "lookback_days": 30})
    assert subset(await self.window(w), {"requested_from": "2026-01-01", "lookback_days": 180})

  async def test_keeps_the_window_of_a_done_first_import_when_a_renewal_activates_the_connection_again(self, w: World) -> None:
    await w.sql(
      """UPDATE bank_connections SET initial_sync_completed_at = now(), initial_sync_requested_from = '2025-10-01',
           initial_sync_lookback_days = 120 WHERE id = :id""",
      id=w.connection_id,
    )
    await w.save(await w.token(), initial_sync={"requested_from": "2026-06-01", "lookback_days": 30})
    assert await self.window(w) == {"status": "active", "requested_from": "2025-10-01", "lookback_days": 120}

  @pytest.mark.parametrize(
    "invalid",
    [
      [1],
      {"lookback_days": 30},
      {"requested_from": "2999-01-01", "lookback_days": 30},
      {"requested_from": "2026-01-01", "lookback_days": 0},
      {"requested_from": "2026-01-01", "lookback_days": 1.5},
      {"requested_from": "2026-01-01", "lookback_days": "30"},
      {"requested_from": "2026-01-01", "lookback_days": 366},
    ],
    ids=["not an object", "a missing date", "a date in the future", "zero days", "a fraction of a day", "days as text", "more than a year"],
  )
  async def test_refuses_without_a_write(self, w: World, invalid: Any) -> None:
    before = await w.state()
    token = await w.token()
    refused = await refusal(w.session, w.save(token, initial_sync=invalid))
    assert (refused.code, refused.message) == ("22023", "BANK_SELECTION_INVALID")
    assert await w.state() == before

  async def test_leaves_no_sql_signature_behind_and_the_window_optional(self, w: World) -> None:
    # The TS pinned the grants of the seven-argument signature and that the six-argument one is gone.
    count = "SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = 'public' AND p.proname = :name"
    assert await scalar(w.session, count, name="save_bank_account_selection") == 0
    assert inspect.signature(save_bank_account_selection_rpc).parameters["initial_sync"].default is None


# ── Configuration writers and company coordination: two connections that really commit ──────────────────────


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "bank_account_selection") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  async with scratch_engine_for(scratch_url, "test_bank_account_selection") as engine:
    yield engine


async def committed_world(engine: AsyncEngine) -> World:
  async with AsyncSession(engine, expire_on_commit=False) as seed:
    owner, voucher = await seed_owner(seed)
    world = await set_up(seed, owner, voucher)
    await seed.commit()
  return world


class TestConfigurationWritersAndCompanyCoordination:
  @pytest.mark.parametrize("kind", ["cash-insert", "cash-update", "connection-update", "connection-insert"])
  async def test_rejects_a_writer_while_a_repair_owns_the_company(self, scratch_engine: AsyncEngine, kind: str) -> None:
    base = await committed_world(scratch_engine)
    async with AsyncSession(scratch_engine, expire_on_commit=False) as client, AsyncSession(scratch_engine, expire_on_commit=False) as other:
      await base.on(client).save(await base.on(client).token())
      await client.commit()
      await client.execute(text("SELECT public.lock_cash_account_company(:c)"), {"c": base.owner.company_id})
      await statement_timeout(other, "3s")
      statements = {
        "cash-insert": "INSERT INTO cash_accounts(company_id, ledger_account, currency) VALUES (:c, '1939', 'SEK')",
        "cash-update": "UPDATE cash_accounts SET name = 'Changed' WHERE company_id = :c",
        "connection-update": "UPDATE bank_connections SET session_id = 'Changed' WHERE id = :id",
        "connection-insert": "INSERT INTO bank_connections(company_id, user_id, status) VALUES (:c, :u, 'revoked')",
      }
      write = other.execute(text(statements[kind]), {"c": base.owner.company_id, "id": base.connection_id, "u": base.owner.user_id})
      assert (await pending_refusal(write)).code == "PT409"
      await other.rollback()
      await client.rollback()

  async def test_waits_company_first_then_rejects_the_stale_snapshot_after_another_configuration_writer_commits(self, scratch_engine: AsyncEngine) -> None:
    base = await committed_world(scratch_engine)
    async with AsyncSession(scratch_engine, expire_on_commit=False) as client, AsyncSession(scratch_engine, expire_on_commit=False) as other:
      token = await base.on(client).token()
      await client.commit()
      await base.on(client).sql("UPDATE bank_connections SET session_id = 'renewed-session' WHERE id = :id", id=base.connection_id)
      await statement_timeout(other, "8s")
      pid = await backend_pid(other)
      pending = asyncio.create_task(base.on(other).save(token))
      await wait_blocked(scratch_engine, pid)
      # The waiting writer must not own cash rows ahead of the company lock.
      await client.execute(text("SELECT 1 FROM cash_accounts WHERE company_id = :c FOR UPDATE NOWAIT"), {"c": base.owner.company_id})
      await client.commit()
      assert (await pending_refusal(pending)).code == "PT409"
      await other.rollback()
