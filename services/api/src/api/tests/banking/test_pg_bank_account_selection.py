"""Port of tests/pg/bank-account-selection.pg.test.ts (25): the read_bank_configuration and save_bank_account_selection
RPCs (api.cash_accounts.configuration), the promotion they run, and the kept configuration-writer guard.

Caller roles become session contexts (pg_world). Not here: the `anon` row of "denies %s writes" (no anonymous database
caller, PLAN 4.1 step 4; DECISIONS banking.tests.01). "allows authenticated company creation to seed its default cash
account" calls tenancy's port of create_company_with_owner as the signed-in user. The five coordination cases run on a
scratch database of this module's own.
"""

import asyncio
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
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry, insert_user, seed_company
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

  async def save(self, token: str, selections: Any = None, chart: Any = None, actor: UUID | None = None) -> dict[str, Any]:
    return await save_bank_account_selection_rpc(
      self.session,
      self.owner.company_id,
      actor or self.owner.user_id,
      self.connection_id,
      token,
      json.loads(json.dumps(SELECTION if selections is None else selections)),
      json.loads(json.dumps(CHARTS if chart is None else chart)),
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
