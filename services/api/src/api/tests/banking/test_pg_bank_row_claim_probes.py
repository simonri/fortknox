"""Port of tests/pg/bank-row-claim-probes.pg.test.ts (7): posted_entries_naming_bank_row answers "which posted verifikat
name this bank row" (source_id or bank booking context) on the two indexes instead of a scan of every verifikat of the
company (crm#1683, crm#1702). The rows it returns, and so what the kept cash_transaction_is_movable and
guard_cash_transaction_binding refuse, stay the same. The mover is promote_psd2_cash_account (api.cash_accounts.psd2)."""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.journal_rpc import commit_journal_entry
from api.cash_accounts.psd2 import promote_psd2_cash_account
from api.tests.banking.pg_world import as_user, refusal, rows, scalar
from api.tests.fixtures.pg import Line, Seeded, insert_lines, insert_transaction, seed_company, set_active_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

IBAN = "SE0000000000000000000017"
UID = "pg-claim-probe-uid"
SESSION_ID = "pg-claim-probe-session"
DAY = date(2026, 6, 1)


@dataclass(frozen=True, slots=True)
class World:
  session: AsyncSession
  owner: Seeded
  other: Seeded
  keeper_id: UUID
  twin_id: UUID
  connection_id: UUID

  async def bank_row(self) -> UUID:
    return await insert_transaction(
      self.session, self.owner.company_id, self.owner.user_id, amount=-25, transaction_date=DAY, description="PG claim probe", cash_account_id=self.twin_id
    )

  async def entry(self, tx: UUID, *, booked_from: bool = False, posted: bool = True) -> UUID:
    """A verifikat naming the row in its bank booking context, and as its source when `booked_from`."""
    entry_id = uuid4()
    context = [
      {
        "transaction_id": str(tx),
        "cash_account_id": str(self.twin_id),
        "settlement_account": "1931",
        "date": DAY.isoformat(),
        "amount": -25,
        "currency": "SEK",
      }
    ]
    await self.session.execute(
      text("""INSERT INTO journal_entries (id, company_id, user_id, fiscal_period_id, voucher_number, entry_date, description, source_type, source_id,
                status, bank_booking_context)
              VALUES (:id, :c, :u, :fp, 0, :d, 'PG claim probe', :type, :source, 'draft', CAST(:context AS jsonb))"""),
      {
        "id": entry_id,
        "c": self.owner.company_id,
        "u": self.owner.user_id,
        "fp": self.owner.fiscal_period_id,
        "d": DAY,
        "type": "bank_transaction" if booked_from else "manual",
        "source": tx if booked_from else None,
        "context": json.dumps(context),
      },
    )
    await insert_lines(self.session, entry_id, (Line("1931", credit_amount=25), Line("2999", debit_amount=25)))
    if posted:
      await commit_journal_entry(self.session, self.owner.company_id, entry_id)
    return entry_id

  async def naming(self, company_id: UUID, tx: UUID) -> list[UUID]:
    # DISTINCT: a bank_transaction verifikat names its row by source and by context.
    found = await rows(self.session, "SELECT DISTINCT e FROM public.posted_entries_naming_bank_row(:c, :t) e", c=company_id, t=tx)
    return sorted(r["e"] for r in found)

  async def movable(self, tx: UUID) -> bool:
    return await scalar(self.session, "SELECT public.cash_transaction_is_movable(:c, :t)", c=self.owner.company_id, t=tx)

  async def move(self, tx: UUID) -> None:
    await self.session.execute(text("UPDATE transactions SET cash_account_id = :k WHERE id = :t"), {"t": tx, "k": self.keeper_id})

  async def move_onto_the_history_ledger(self) -> dict[str, Any]:
    return await promote_psd2_cash_account(
      self.session,
      self.owner.company_id,
      {
        "bank_connection_id": str(self.connection_id),
        "external_uid": UID,
        "currency": "SEK",
        "ledger_account": "1930",
        "iban": IBAN,
        "expected_session_id": SESSION_ID,
        "user_chosen_ledger": True,
      },
    )

  async def expect_moved(self, open_rows: Sequence[UUID], named: UUID) -> None:
    found = await rows(self.session, "SELECT id, cash_account_id FROM transactions WHERE company_id = :c", c=self.owner.company_id)
    assert {r["id"]: r["cash_account_id"] for r in found} == {**dict.fromkeys(open_rows, self.keeper_id), named: self.twin_id}


@pytest_asyncio.fixture
async def w(session: AsyncSession) -> World:
  owner = await seed_company(session)
  world = World(session, owner, await seed_company(session), uuid4(), uuid4(), uuid4())
  await session.execute(
    text("""INSERT INTO bank_connections (id, company_id, user_id, session_id, status, accounts_data)
            VALUES (:id, :c, :u, :s, 'active', CAST(:a AS jsonb))"""),
    {
      "id": world.connection_id,
      "c": owner.company_id,
      "u": owner.user_id,
      "s": SESSION_ID,
      "a": json.dumps([{"uid": UID, "currency": "SEK", "iban": IBAN, "enabled": True, "ledger_account": "1931"}]),
    },
  )
  # The history row (a manual import on 1930) and the connected account's own row on 1931.
  await session.execute(
    text("INSERT INTO cash_accounts (id, company_id, ledger_account, currency, source) VALUES (:id, :c, '1930', 'SEK', 'manual')"),
    {"id": world.keeper_id, "c": owner.company_id},
  )
  await session.execute(
    text("""INSERT INTO cash_accounts (id, company_id, ledger_account, currency, iban, bank_connection_id, external_uid)
            VALUES (:id, :c, '1931', 'SEK', :iban, :b, :uid)"""),
    {"id": world.twin_id, "c": owner.company_id, "iban": IBAN, "b": world.connection_id, "uid": UID},
  )
  return world


class TestPostedEntriesNamingBankRow:
  async def test_names_a_posted_verifikat_by_its_bank_booking_context_and_by_its_source(self, w: World) -> None:
    tx = await w.bank_row()
    by_context = await w.entry(tx)
    assert await w.naming(w.owner.company_id, tx) == [by_context]

    tx2 = await w.bank_row()
    by_source = await w.entry(tx2, booked_from=True)
    assert await w.naming(w.owner.company_id, tx2) == [by_source]

  async def test_names_nothing_for_a_draft_an_unrelated_row_or_another_company(self, w: World) -> None:
    tx = await w.bank_row()
    await w.entry(tx, posted=False)
    assert await w.naming(w.owner.company_id, tx) == []

    named = await w.bank_row()
    await w.entry(named)
    assert await w.naming(w.owner.company_id, tx) == []
    assert await w.naming(w.other.company_id, named) == []


class TestTheMoversKeepTheirRefusals:
  async def test_a_row_named_by_a_posted_context_is_not_movable_and_its_binding_cannot_move(self, w: World) -> None:
    tx = await w.bank_row()
    assert await w.movable(tx) is True
    await w.entry(tx)
    assert await w.movable(tx) is False
    refused = await refusal(w.session, w.move(tx))
    assert (refused.code, refused.message) == ("PT409", "BANK_ANCHOR_BINDING_IN_USE")

  async def test_moving_the_account_onto_the_history_ledger_moves_the_open_rows_and_leaves_the_named_one(self, w: World) -> None:
    open_rows = [await w.bank_row() for _ in range(25)]
    named = await w.bank_row()
    await w.entry(named)

    assert (await w.move_onto_the_history_ledger())["moved"] == len(open_rows)
    await w.expect_moved(open_rows, named)


class TestAPersonMovingTheAccount:
  # Accounted: under the journal_entries select policy Postgres may not use the GIN index for jsonb @>, so the guard runs as
  # its owner. The function is kept with those properties; a person is the session context here.
  async def test_the_binding_guard_runs_as_its_owner_with_an_empty_search_path(self, w: World) -> None:
    [guard] = await rows(w.session, "SELECT prosecdef, proconfig FROM pg_proc WHERE oid = 'public.guard_cash_transaction_binding()'::regprocedure")
    assert guard["prosecdef"] is True
    assert 'search_path=""' in guard["proconfig"]

  async def test_moves_the_open_rows_and_keeps_the_named_one_as_authenticated(self, w: World) -> None:
    await set_active_company(w.session, w.owner.user_id, w.owner.company_id)
    open_rows = [await w.bank_row() for _ in range(5)]
    named = await w.bank_row()
    await w.entry(named)

    await as_user(w.session, w.owner.user_id, w.owner.company_id)
    assert (await w.move_onto_the_history_ledger())["moved"] == len(open_rows)
    await w.expect_moved(open_rows, named)
    refused = await refusal(w.session, w.move(named))
    assert (refused.code, refused.message) == ("PT409", "BANK_ANCHOR_BINDING_IN_USE")


class TestTheContextIndex:
  async def test_keeps_no_pending_list_so_a_lookup_reads_the_index_proper(self, session: AsyncSession) -> None:
    options = await scalar(session, "SELECT reloptions FROM pg_class WHERE oid = 'public.journal_entries_posted_bank_context_idx'::regclass")
    assert "fastupdate=off" in options
