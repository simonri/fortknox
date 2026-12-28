"""Port of tests/pg/inline-rattelse-opening-balance.pg.test.ts (20260831150000_inline_rattelse_opening_balance, 6 cases):
the inline line rättelse (BFL 5 kap 5 §, track 2) admits opening balance verifikat, so an IB in an open unlocked year is
edited in place, without a storno, and the original lines survive in journal_entry_rattelse_log.

As in the TS, the RPC (engine.correct_entry_lines_inline) runs without a signed-in user and names its actor.
"""

import json
import re
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import engine, journal_rpc
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# What moves the IB on 1930 from 50 000 to 55 000.
CORRECTED = [
  {"account_number": "1930", "debit_amount": 55000, "credit_amount": 0, "line_description": "IB 1930"},
  {"account_number": "2091", "debit_amount": 0, "credit_amount": 5000, "line_description": "IB-rättelse 2091"},
]


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)


async def _insert_accounts(session: AsyncSession, s: Seeded, *numbers: str) -> None:
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance)
      SELECT :u, :c, number, 'Testkonto ' || number, left(number, 1)::int, 'asset', 'debit' FROM unnest(CAST(:numbers AS text[])) number
      ON CONFLICT DO NOTHING
    """),
    {"u": s.user_id, "c": s.company_id, "numbers": list(numbers)},
  )


async def _posted_ib(session: AsyncSession, s: Seeded, *, voucher_number: int = 1, link: bool = True, source_type: str = "opening_balance") -> UUID:
  lines = (Line("1930", debit_amount=50000, line_description="IB 1930"), Line("2091", credit_amount=50000, line_description="IB 2091"))
  entry_id = await insert_posted_journal_entry(session, s, voucher_number=voucher_number, source_type=source_type, lines=lines)
  if link:
    await session.execute(
      text("UPDATE fiscal_periods SET opening_balance_entry_id = :e, opening_balances_set = true WHERE id = :p"), {"e": entry_id, "p": s.fiscal_period_id}
    )
  return entry_id


async def _strike(session: AsyncSession, s: Seeded, entry_id: UUID, account: str, new_lines: list[dict[str, Any]]) -> dict[str, Any]:
  """Strike the verifikat's line on `account` and put `new_lines` in its place."""
  line_id = await scalar(session, "SELECT id::text FROM journal_entry_lines WHERE journal_entry_id = :e AND account_number = :a", e=entry_id, a=account)
  assert line_id is not None
  return await engine.correct_entry_lines_inline(session, s.company_id, str(entry_id), [line_id], new_lines, s.user_id)


async def _lines(session: AsyncSession, entry_id: UUID) -> list[tuple[str, Decimal]]:
  found = await session.execute(
    text("SELECT account_number, debit_amount - credit_amount FROM journal_entry_lines WHERE journal_entry_id = :e ORDER BY sort_order, account_number"),
    {"e": entry_id},
  )
  return [(account, net) for account, net in found]


async def _refuses(session: AsyncSession, s: Seeded, entry_id: UUID, new_lines: list[dict[str, Any]], message: str) -> None:
  before = await _lines(session, entry_id)
  with pytest.raises(journal_rpc.RpcError, match=re.escape(message)):
    await _strike(session, s, entry_id, "1930", new_lines)
  assert await _lines(session, entry_id) == before


class TestInlineRattelseOfOpeningBalances:
  async def test_edits_the_linked_ib_in_place_lines_replaced_link_untouched_rattelse_logged(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await _insert_accounts(session, s, "1930", "2091")
    entry_id = await _posted_ib(session, s)

    result = await _strike(session, s, entry_id, "1930", CORRECTED)
    assert (result["struck_count"], result["added_count"]) == (1, 2)
    assert result["log_id"]

    # Same entry, still posted, still the period's linked IB.
    assert await scalar(session, "SELECT opening_balance_entry_id FROM fiscal_periods WHERE id = :p", p=s.fiscal_period_id) == entry_id
    assert await scalar(session, "SELECT status FROM journal_entries WHERE id = :e", e=entry_id) == "posted"
    lines = await _lines(session, entry_id)
    assert len(lines) == 3
    assert sum(net for account, net in lines if account == "1930") == 55000

    log = (await session.execute(text("SELECT rattelse_type, struck_lines FROM journal_entry_rattelse_log WHERE journal_entry_id = :e"), {"e": entry_id})).one()
    assert log.rattelse_type == "lines"
    assert "1930" in json.dumps(log.struck_lines)

  async def test_refuses_an_ib_entry_that_is_not_the_periods_current_linked_opening_balance(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await _insert_accounts(session, s, "1930", "2091")
    entry_id = await _posted_ib(session, s, link=False)
    await _refuses(session, s, entry_id, CORRECTED, "inte periodens aktuella")

  async def test_refuses_when_the_period_carries_a_posted_bokslut(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await _insert_accounts(session, s, "1930", "2091")
    entry_id = await _posted_ib(session, s)
    bokslut = (Line("8999", debit_amount=100), Line("2099", credit_amount=100))
    await insert_posted_journal_entry(session, s, voucher_number=9, source_type="year_end", lines=bokslut)
    await _refuses(session, s, entry_id, CORRECTED, "bokslut")

  async def test_refuses_pl_accounts_in_ib_replacement_lines(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await _insert_accounts(session, s, "1930", "3001")
    entry_id = await _posted_ib(session, s)
    await _refuses(session, s, entry_id, [{"account_number": "3001", "debit_amount": 50000, "credit_amount": 0}], "Resultatkonton")

  async def test_still_refuses_structural_entries(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await _insert_accounts(session, s, "1930")
    entry_id = await _posted_ib(session, s, source_type="year_end", link=False, voucher_number=4)
    await _refuses(session, s, entry_id, [{"account_number": "1930", "debit_amount": 55000, "credit_amount": 0}], "kan inte rättas radvis")

  async def test_keeps_allowing_pl_accounts_on_ordinary_verifikat(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await _insert_accounts(session, s, "1930", "5010")
    lines = (Line("5010", debit_amount=1000), Line("1930", credit_amount=1000))
    entry_id = await insert_posted_journal_entry(session, s, voucher_number=8, lines=lines)
    corrected = {"account_number": "5010", "debit_amount": 1000, "credit_amount": 0, "line_description": "Rättad kostnad"}
    result = await _strike(session, s, entry_id, "5010", [corrected])
    assert result["added_count"] == 1
