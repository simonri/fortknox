"""Port of tests/pg/bank-callback-renewal-drops-account.pg.test.ts (5): finalize_bank_callback on a renewal. A cash row
of an account the new consent no longer lists is released as disconnect_bank_connection releases one, and nothing else
moves (crm#1711)."""

import json
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.journal_rpc import commit_journal_entry
from api.cash_accounts.configuration import finalize_bank_callback_rpc, read_bank_callback_configuration
from api.tests.banking.pg_world import scalar, subset
from api.tests.fixtures.pg import Seeded, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

KEPT: dict[str, Any] = {"uid": "renewal-kept", "currency": "SEK", "iban": "SE0000000000000000000081", "enabled": True}
DROPPED: dict[str, Any] = {"uid": "renewal-dropped", "currency": "SEK", "iban": "SE0000000000000000000082", "enabled": True}


def chart(ledger: str) -> dict[str, Any]:
  return {
    "account_number": ledger,
    "account_name": "Renewal bank",
    "account_class": 1,
    "account_group": "19",
    "account_type": "asset",
    "normal_balance": "debit",
  }


def mirror(account: dict[str, Any], ledger: str, reuse: str | None) -> dict[str, Any]:
  return {"uid": account["uid"], "ledger_account": ledger, "reuse_cash_account_id": reuse}


def without(row: dict[str, Any], *keys: str) -> dict[str, Any]:
  return {k: v for k, v in row.items() if k not in keys}


def without_binding(row: dict[str, Any]) -> dict[str, Any]:
  return without(row, "bank_connection_id", "external_uid", "updated_at")


@dataclass(frozen=True, slots=True)
class World:
  session: AsyncSession
  owner: Seeded
  connection_id: UUID
  oauth_state: str

  async def sql(self, statement: str, **params: Any) -> None:
    await self.session.execute(text(statement), params)

  async def finalize(self, accounts: list[Any], mirrors: list[Any], charts: list[Any]) -> dict[str, Any]:
    read = await read_bank_callback_configuration(self.session, self.owner.company_id, self.owner.user_id, self.connection_id, self.oauth_state)
    return await finalize_bank_callback_rpc(
      self.session,
      self.owner.company_id,
      self.owner.user_id,
      self.connection_id,
      self.oauth_state,
      read["token"],
      str(uuid4()),
      "2027-01-01T00:00:00Z",
      json.loads(json.dumps(accounts)),
      mirrors,
      charts,
      {},
    )

  async def renewal(self, prior: list[Any]) -> None:
    """The row as an in-place renewal finds it: expired, the old session, the accounts it carried."""
    await self.sql(
      "UPDATE bank_connections SET status = 'expired', session_id = :s, accounts_data = CAST(:a AS jsonb) WHERE id = :id",
      id=self.connection_id,
      s=str(uuid4()),
      a=json.dumps(prior),
    )

  async def cash(self, ledger: str, uid: str | None, iban: str, conn: UUID | None, *, primary: bool = False, source: str = "enable_banking") -> str:
    id_ = uuid4()
    await self.sql(
      """INSERT INTO cash_accounts(id, company_id, ledger_account, currency, bank_connection_id, external_uid, iban, is_primary, source, name,
           balance, available_balance, balance_updated_at)
         VALUES (:id, :c, :l, 'SEK', :b, :u, :iban, :primary, :source, 'Renewal account', 35000.5, 35000.5, '2026-10-26T09:01:00Z')""",
      id=id_,
      c=self.owner.company_id,
      l=ledger,
      b=conn,
      u=uid,
      iban=iban,
      primary=primary,
      source=source,
    )
    return str(id_)

  async def cash_rows(self) -> dict[str, dict[str, Any]]:
    return await scalar(self.session, "SELECT jsonb_object_agg(c.id, to_jsonb(c)) FROM cash_accounts c WHERE company_id = :c", c=self.owner.company_id)


@pytest_asyncio.fixture
async def w(session: AsyncSession) -> World:
  owner = await seed_company(session)
  world = World(session, owner, uuid4(), str(uuid4()))
  await world.sql(
    """INSERT INTO bank_connections(id, company_id, user_id, bank_name, provider, status, oauth_state)
       VALUES (:id, :c, :u, 'Renewal bank', 'seb-se', 'pending', :st)""",
    id=world.connection_id,
    c=owner.company_id,
    u=owner.user_id,
    st=world.oauth_state,
  )
  return world


class TestReleasesWhatARenewedConsentNoLongerLists:
  async def test_keeps_every_row_bound_when_the_renewed_consent_lists_all_accounts(self, w: World) -> None:
    await w.renewal([KEPT, DROPPED])
    a = await w.cash("1930", KEPT["uid"], KEPT["iban"], w.connection_id, primary=True)
    b = await w.cash("1932", DROPPED["uid"], DROPPED["iban"], w.connection_id)
    before = await w.cash_rows()
    receipt = await w.finalize([KEPT, DROPPED], [mirror(KEPT, "1930", a), mirror(DROPPED, "1932", b)], [chart("1930"), chart("1932")])
    assert [x["uid"] for x in receipt["accounts"]] == [KEPT["uid"], DROPPED["uid"]]
    after = await w.cash_rows()
    for id_ in (a, b):
      assert subset(after[id_], {"bank_connection_id": str(w.connection_id), "external_uid": before[id_]["external_uid"]})

  async def test_keeps_a_row_bound_when_the_bank_re_issues_its_uid_for_the_same_account(self, w: World) -> None:
    await w.renewal([KEPT])
    a = await w.cash("1930", KEPT["uid"], KEPT["iban"], w.connection_id)
    reissued = {**KEPT, "uid": "renewal-kept-new-uid"}
    await w.finalize([reissued], [mirror(reissued, "1930", a)], [chart("1930")])
    assert subset((await w.cash_rows())[a], {"bank_connection_id": str(w.connection_id), "external_uid": reissued["uid"]})

  async def test_releases_only_the_dropped_account_keeping_its_row_balance_transactions_and_posted_entries(self, w: World) -> None:
    await w.renewal([KEPT, DROPPED])
    a = await w.cash("1930", KEPT["uid"], KEPT["iban"], w.connection_id, primary=True)
    b = await w.cash("1932", DROPPED["uid"], DROPPED["iban"], w.connection_id)
    entry_id, transaction_id = uuid4(), uuid4()
    await w.sql(
      """INSERT INTO journal_entries(id, company_id, user_id, fiscal_period_id, entry_date, description, status, source_type, voucher_number)
         VALUES (:id, :c, :u, :p, '2026-06-01', 'PG renewal voucher', 'draft', 'manual', 0)""",
      id=entry_id,
      c=w.owner.company_id,
      u=w.owner.user_id,
      p=w.owner.fiscal_period_id,
    )
    await w.sql(
      "INSERT INTO journal_entry_lines(journal_entry_id, account_number, debit_amount, credit_amount) VALUES (:id, '1932', 0, 100), (:id, '2999', 100, 0)",
      id=entry_id,
    )
    await commit_journal_entry(w.session, w.owner.company_id, entry_id)
    await w.sql(
      """INSERT INTO transactions(id, company_id, user_id, currency, date, amount, description, cash_account_id, bank_connection_id, journal_entry_id)
         VALUES (:id, :c, :u, 'SEK', '2026-06-01', -100, 'PG renewal booked row', :cash, :b, :je)""",
      id=transaction_id,
      c=w.owner.company_id,
      u=w.owner.user_id,
      cash=b,
      b=w.connection_id,
      je=entry_id,
    )

    async def ledger() -> dict[str, Any]:
      return await scalar(
        w.session,
        """SELECT jsonb_build_object(
             'entry', (SELECT to_jsonb(j) FROM journal_entries j WHERE id = :je),
             'lines', (SELECT jsonb_agg(to_jsonb(l) ORDER BY id) FROM journal_entry_lines l WHERE journal_entry_id = :je),
             'transactions', (SELECT jsonb_agg(to_jsonb(t) ORDER BY id) FROM transactions t WHERE company_id = :c))""",
        je=entry_id,
        c=w.owner.company_id,
      )

    before, ledger_before = await w.cash_rows(), await ledger()

    receipt = await w.finalize([KEPT], [mirror(KEPT, "1930", a)], [chart("1930")])

    assert [x["uid"] for x in receipt["accounts"]] == [KEPT["uid"]]
    after = await w.cash_rows()
    assert subset(after[a], {"bank_connection_id": str(w.connection_id), "external_uid": KEPT["uid"], "is_primary": True})
    assert subset(after[b], {"bank_connection_id": None, "external_uid": None})
    # Only the binding goes: ledger, primary flag, enabled flag, source, IBAN and the last observations stay.
    assert without_binding(after[b]) == without_binding(before[b])
    assert await ledger() == ledger_before
    assert subset(
      ledger_before["transactions"][0],
      {"id": str(transaction_id), "cash_account_id": b, "bank_connection_id": str(w.connection_id), "journal_entry_id": str(entry_id)},
    )

  async def test_leaves_a_first_connect_as_it_was_new_rows_bound_a_manual_row_untouched(self, w: World) -> None:
    manual = await w.cash("1940", None, "SE0000000000000000000089", None, source="manual")
    before = await w.cash_rows()
    await w.finalize([KEPT, DROPPED], [mirror(KEPT, "1930", None), mirror(DROPPED, "1932", None)], [chart("1930"), chart("1932")])
    after = await w.cash_rows()
    assert {r["external_uid"] for r in after.values() if r["bank_connection_id"] == str(w.connection_id)} == {KEPT["uid"], DROPPED["uid"]}
    assert without(after[manual], "updated_at") == without(before[manual], "updated_at")

  async def test_never_touches_rows_of_another_connection_even_under_the_dropped_uid(self, w: World) -> None:
    other = uuid4()
    await w.sql(
      """INSERT INTO bank_connections(id, company_id, user_id, bank_name, provider, status, session_id, accounts_data)
         VALUES (:id, :c, :u, 'Other bank', 'lunar-se', 'active', :s, CAST(:a AS jsonb))""",
      id=other,
      c=w.owner.company_id,
      u=w.owner.user_id,
      s=str(uuid4()),
      a=json.dumps(
        [
          {"uid": DROPPED["uid"], "currency": "SEK", "iban": "SE0000000000000000000083", "enabled": True},
          {"uid": "other-only", "currency": "SEK", "iban": "SE0000000000000000000084", "enabled": True},
        ]
      ),
    )
    same_uid = await w.cash("1933", DROPPED["uid"], "SE0000000000000000000083", other)
    other_only = await w.cash("1934", "other-only", "SE0000000000000000000084", other)
    await w.renewal([KEPT, DROPPED])
    a = await w.cash("1930", KEPT["uid"], KEPT["iban"], w.connection_id, primary=True)
    b = await w.cash("1932", DROPPED["uid"], DROPPED["iban"], w.connection_id)
    before = await w.cash_rows()

    await w.finalize([KEPT], [mirror(KEPT, "1930", a)], [chart("1930")])

    after = await w.cash_rows()
    assert subset(after[b], {"bank_connection_id": None, "external_uid": None})
    for id_ in (same_uid, other_only):
      assert without(after[id_], "updated_at") == without(before[id_], "updated_at")
    assert subset(after[same_uid], {"bank_connection_id": str(other), "external_uid": DROPPED["uid"]})
