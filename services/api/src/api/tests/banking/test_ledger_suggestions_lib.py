"""Port of src/lib/cash-accounts/__tests__/ledger-suggestions.test.ts (12): what a ledger-account suggestion says and the
bank picker's save request that makes it. The connections, cash accounts and chart are real rows; the two RPCs' answers are
given, as in the TS (test_ledger_suggestions_route.py runs them against real verifikat)."""

import json
from collections.abc import Sequence
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.bookkeeping.rows import pg_error_code
from api.cash_accounts import ledger_suggestions
from api.cash_accounts.ledger_suggestions import load_ledger_suggestions
from api.models.user import User
from api.tests.banking.bank_feed_fakes import AsyncSpy
from api.tests.banking.conftest import insert_cash_account
from api.tests.ledger.conftest import insert_account
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def account_id(number: str) -> str:
  """The TS's cash account ids ('4417') as uuids, in the same order."""
  return f"00000000-0000-4000-8000-{number.zfill(12)}"


CONN_1, CONN_2, CONN_3 = (f"10000000-0000-4000-8000-00000000000{n}" for n in (1, 2, 3))


def stored(number: str, **overrides: Any) -> dict[str, Any]:
  return {"uid": f"uid-{number}", "iban": f"SE00000000000000000{number.zfill(5)}", "currency": "SEK", "enabled": True, **overrides}


def hits(number: str, ledger: str, n: int) -> dict[str, Any]:
  return {"cash_account_id": account_id(number), "kind": "transactions", "ledger_account": ledger, "hits": n, "balance_date": None}


def balance(number: str, ledger: str, day: str) -> dict[str, Any]:
  return {"cash_account_id": account_id(number), "kind": "balance", "ledger_account": ledger, "hits": None, "balance_date": day}


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.company, self.user = session, company, user
    self.evidence, self.booked = AsyncSpy([]), AsyncSpy(0)
    monkeypatch.setattr(ledger_suggestions, "cash_account_ledger_evidence", self.evidence)
    monkeypatch.setattr(ledger_suggestions, "cash_account_booked_rows", self.booked)

  async def connection(self, connection_id: str, accounts: Sequence[dict[str, Any]], *, status: str = "active") -> None:
    await self.session.execute(
      text("INSERT INTO bank_connections (id, user_id, company_id, bank_name, status, accounts_data) VALUES (:id, :u, :c, 'Testbanken', :s, :a)"),
      {"id": UUID(connection_id), "u": self.user.id, "c": self.company, "s": status, "a": json.dumps(accounts)},
    )

  async def cash(self, number: str, ledger: str, **overrides: Any) -> None:
    connection = overrides.pop("bank_connection_id", CONN_1)
    values = {"external_uid": f"uid-{number}", "iban": f"SE00000000000000000{number.zfill(5)}", "name": f"Konto {number}", **overrides}
    await insert_cash_account(
      self.session,
      self.company,
      id=UUID(account_id(number)),
      ledger_account=ledger,
      bank_connection_id=UUID(connection) if connection else None,
      **values,
    )

  async def chart(self, **names: str) -> None:
    for number, name in names.items():
      await insert_account(self.session, self.company, self.user.id, number.removeprefix("a"), account_name=name)

  async def suggestions(self) -> list[dict[str, Any]]:
    return (await load_ledger_suggestions(self.session, self.company)).suggestions


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  await session.execute(text("DELETE FROM cash_accounts WHERE company_id = :c"), {"c": company})
  await session.execute(text("DELETE FROM chart_of_accounts WHERE company_id = :c AND account_number LIKE '19%'"), {"c": company})
  return World(session, company, user, monkeypatch)


async def test_reads_no_ledger_evidence_for_a_company_with_no_connected_bank_account(world: World) -> None:
  await world.cash("1", "1930", bank_connection_id=None, external_uid=None)
  result = await load_ledger_suggestions(world.session, world.company)
  assert (result.connection_found, result.suggestions) == (True, [])
  assert world.evidence.calls == []


async def test_does_not_count_an_account_left_on_a_revoked_connection_as_connected(world: World) -> None:
  await world.connection(CONN_1, [stored("4417")], status="revoked")
  await world.cash("4417", "1940")
  assert await world.suggestions() == []
  assert world.evidence.calls == []


async def test_answers_a_move_with_its_names_its_booked_transactions_and_the_picker_request_that_makes_it(world: World) -> None:
  await world.connection(
    CONN_1,
    [
      stored("4417"),
      stored("2210"),
      stored("9999", enabled=False),
      # A mirror card account is never switched on, whatever its flag says.
      {"uid": "uid-card", "name": "SVEA_MQ_Debit_B2B", "currency": "SEK", "enabled": True},
    ],
  )
  await world.cash("4417", "1940")
  await world.cash("2210", "1930")
  await world.chart(a1920="PlusGiro", a1940="Övriga bankkonton")
  world.evidence.answer = [hits("4417", "1920", 46)]
  world.booked.answer = 12

  assert await world.suggestions() == [
    {
      "id": f"move:{account_id('4417')}>1920",
      "kind": "move",
      "accounts": [
        {
          "cash_account_id": account_id("4417"),
          "connection_id": CONN_1,
          "uid": "uid-4417",
          "label": "••4417",
          "from_ledger": "1940",
          "from_ledger_name": "Övriga bankkonton",
          "to_ledger": "1920",
          "to_ledger_name": "PlusGiro",
          "basis": "transactions",
          "hits": 46,
          "balance_date": None,
          "booked_rows": 12,
        }
      ],
      # Only the moved account is mapped: every other account keeps its ledger account.
      "selection": {
        "connection_id": CONN_1,
        "enabled_uids": ["uid-4417", "uid-2210"],
        "account_mappings": [{"uid": "uid-4417", "ledger_account": "1920"}],
      },
      "one_click": True,
      "two_connections": False,
    }
  ]
  assert [args for args, _ in world.evidence.calls] == [(world.session, world.company)]
  assert [args for args, _ in world.booked.calls] == [(world.session, world.company, account_id("4417"))]


async def test_names_an_account_without_an_iban_by_its_name_and_a_ledger_account_without_a_chart_name_by_its_number(world: World) -> None:
  await world.connection(CONN_1, [{"uid": "uid-1", "currency": "SEK", "enabled": True}])
  await world.cash("1", "1940", iban=None, name="Sparkonto")
  world.evidence.answer = [balance("1", "1920", "2025-12-31")]
  [suggestion] = await world.suggestions()
  account = suggestion["accounts"][0]
  expected = {"label": "Sparkonto", "to_ledger_name": None, "basis": "balance", "hits": 0, "balance_date": "2025-12-31", "booked_rows": 0}
  assert {key: account[key] for key in expected} == expected


async def test_makes_a_swap_inside_one_connection_a_single_save(world: World) -> None:
  await world.connection(CONN_1, [stored("4417"), stored("2210")])
  await world.cash("4417", "1940")
  await world.cash("2210", "1920")
  world.evidence.answer = [hits("4417", "1920", 46), hits("2210", "1940", 30)]
  [swap] = await world.suggestions()
  assert swap["id"] == f"swap:{account_id('2210')}>1940|{account_id('4417')}>1920"
  assert (swap["kind"], swap["one_click"], swap["two_connections"]) == ("swap", True, False)
  assert swap["selection"] == {
    "connection_id": CONN_1,
    "enabled_uids": ["uid-4417", "uid-2210"],
    "account_mappings": [{"uid": "uid-2210", "ledger_account": "1940"}, {"uid": "uid-4417", "ledger_account": "1920"}],
  }


async def test_makes_a_one_sided_swap_a_single_save_that_moves_both_accounts(world: World) -> None:
  await world.connection(CONN_1, [stored("4417"), stored("2210")])
  # The busy account sits on 1931 because the other one took 1930.
  await world.cash("4417", "1931")
  await world.cash("2210", "1930")
  await world.chart(a1930="Företagskonto")
  world.evidence.answer = [hits("4417", "1930", 46)]
  [swap] = await world.suggestions()
  assert swap["id"] == f"one_sided_swap:{account_id('2210')}>1931|{account_id('4417')}>1930"
  assert (swap["kind"], swap["one_click"], swap["two_connections"]) == ("one_sided_swap", True, False)
  # The account with the evidence first, then the one that makes room.
  assert [(a["label"], a["from_ledger"], a["to_ledger"], a["basis"], a["hits"]) for a in swap["accounts"]] == [
    ("••4417", "1931", "1930", "transactions", 46),
    ("••2210", "1930", "1931", None, 0),
  ]
  # Both accounts are mapped in the one request: one half would put two accounts on 1930.
  assert swap["selection"] == {
    "connection_id": CONN_1,
    "enabled_uids": ["uid-4417", "uid-2210"],
    "account_mappings": [{"uid": "uid-4417", "ledger_account": "1930"}, {"uid": "uid-2210", "ledger_account": "1931"}],
  }
  # Rows booked under the current mapping are counted for both accounts.
  assert [args[2] for args, _ in world.booked.calls] == [account_id("4417"), account_id("2210")]


async def test_offers_no_single_save_for_a_swap_across_two_connections(world: World) -> None:
  await world.connection(CONN_1, [stored("4417")])
  await world.connection(CONN_2, [stored("2210")])
  await world.cash("4417", "1940")
  await world.cash("2210", "1920", bank_connection_id=CONN_2)
  world.evidence.answer = [hits("4417", "1920", 46), hits("2210", "1940", 30)]
  [swap] = await world.suggestions()
  assert (swap["kind"], swap["selection"], swap["one_click"], swap["two_connections"]) == ("swap", None, False, True)


async def test_keeps_the_picker_request_but_not_the_one_click_while_the_connection_waits_for_its_account_selection(world: World) -> None:
  await world.connection(CONN_1, [stored("4417")], status="pending_selection")
  await world.cash("4417", "1940")
  world.evidence.answer = [hits("4417", "1920", 46)]
  [suggestion] = await world.suggestions()
  assert suggestion["one_click"] is False
  assert suggestion["selection"]["account_mappings"] == [{"uid": "uid-4417", "ledger_account": "1920"}]


async def test_finds_the_account_by_iban_when_a_renewed_consent_gave_it_a_new_uid(world: World) -> None:
  await world.connection(CONN_1, [stored("4417", uid="uid-renewed", iban="se00 0000 0000 0000 0000 4417")])
  await world.cash("4417", "1940", iban="SE0000000000000000004417")
  world.evidence.answer = [hits("4417", "1920", 46)]
  [suggestion] = await world.suggestions()
  assert suggestion["accounts"][0]["uid"] == "uid-renewed"
  assert suggestion["selection"]["account_mappings"] == [{"uid": "uid-renewed", "ledger_account": "1920"}]


@pytest.mark.parametrize("accounts", [[stored("8888")], [stored("4417", enabled=False)]], ids=["missing", "switched off"])
async def test_offers_no_save_for_an_account_missing_from_or_switched_off_in_its_connection(world: World, accounts: list[dict[str, Any]]) -> None:
  await world.connection(CONN_1, accounts)
  await world.cash("4417", "1940", iban="SE0000000000000000004417")
  world.evidence.answer = [hits("4417", "1920", 46)]
  [suggestion] = await world.suggestions()
  assert (suggestion["selection"], suggestion["one_click"], suggestion["two_connections"]) == (None, False, False)


async def test_answers_only_the_asked_connection_and_says_so_when_the_company_has_no_such_connection(world: World) -> None:
  await world.connection(CONN_1, [stored("4417")])
  await world.connection(CONN_2, [stored("2210")])
  await world.cash("4417", "1940")
  await world.cash("2210", "1941", bank_connection_id=CONN_2)
  world.evidence.answer = [hits("4417", "1920", 46), hits("2210", "1921", 30)]

  first, second = f"move:{account_id('4417')}>1920", f"move:{account_id('2210')}>1921"
  # The order of the company's cash account rows, which neither read sorts.
  assert sorted(s["id"] for s in await world.suggestions()) == sorted([first, second])
  one = await load_ledger_suggestions(world.session, world.company, connection_id=CONN_2)
  assert [s["id"] for s in one.suggestions] == [second]

  world.evidence.calls.clear()
  missing = await load_ledger_suggestions(world.session, world.company, connection_id=CONN_3)
  assert (missing.connection_found, missing.suggestions) == (False, [])
  assert world.evidence.calls == []


async def test_raises_a_failed_read_with_its_database_code_never_an_empty_answer(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
  await world.connection(CONN_1, [stored("4417")])
  await world.cash("4417", "1940")

  async def timed_out(session: AsyncSession, _company_id: UUID) -> Any:
    await session.execute(text("DO $$ BEGIN RAISE EXCEPTION 'canceling statement due to statement timeout' USING ERRCODE = '57014'; END $$"))

  monkeypatch.setattr(ledger_suggestions, "cash_account_ledger_evidence", timed_out)
  with pytest.raises(DBAPIError) as raised:
    await load_ledger_suggestions(world.session, world.company)
  assert pg_error_code(raised.value) == "57014"
