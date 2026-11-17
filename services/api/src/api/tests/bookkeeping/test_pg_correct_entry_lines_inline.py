"""The ported correct_entry_lines_inline RPC (api.bookkeeping.journal_rpc, reached through the engine) against real
rows: its rules, the reconciliation guard of a bank-anchored verifikat, the line-immutability trigger it has to get past
under gnubok.allow_line_rattelse, and the rättelse log. Extra coverage for bookkeeping.api.02's port of the
20260831150000 function as patched by 20260921181008 and 20260922081830; the route cases are in test_journal_correction_routes.py."""

from uuid import UUID

import pytest
import pytest_asyncio
from api.bookkeeping import engine, journal_rpc
from api.models.user import User
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.bookkeeping.journal_fixtures import entry, ledger
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_transaction
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)


@pytest_asyncio.fixture
async def s(session: AsyncSession, user: User, company: UUID) -> Seeded:
  return await ledger(session, user, company, "5420")


async def lines_of(session: AsyncSession, entry_id: UUID) -> list[tuple[str, str, int, int]]:
  rows = await session.execute(
    text("SELECT id::text, account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :e ORDER BY sort_order"),
    {"e": entry_id},
  )
  return [(i, a, int(d), int(c)) for i, a, d, c in rows]


async def inline(session: AsyncSession, s: Seeded, entry_id: UUID, strike: list[str], new: list[dict[str, object]]) -> dict[str, object]:
  async with as_user(session, s.user_id, s.company_id):
    return await engine.correct_entry_lines_inline(session, s.company_id, str(entry_id), strike, new, s.user_id)


async def refusal(session: AsyncSession, s: Seeded, entry_id: UUID, strike: list[str], new: list[dict[str, object]]) -> journal_rpc.RpcError:
  with pytest.raises(journal_rpc.RpcError) as caught:
    await inline(session, s, entry_id, strike, new)
  return caught.value


def line(account: str, debit: float = 0, credit: float = 0, **extra: object) -> dict[str, object]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit, **extra}


async def test_replaces_a_struck_line_and_logs_both_sides(session: AsyncSession, s: Seeded) -> None:
  entry_id = await entry(session, s, number=1, lines=(Line("6110", debit_amount=100), Line("1930", credit_amount=100)))
  cost = (await lines_of(session, entry_id))[0][0]
  result = await inline(session, s, entry_id, [cost], [line("5420", 100, line_description="  Rätt konto  ", dimensions={"1": "10"})])
  assert (result["struck_count"], result["added_count"], result["total_debit"], result["total_credit"]) == (1, 1, 100.0, 100.0)
  assert [r[1:] for r in await lines_of(session, entry_id)] == [("1930", 0, 100), ("5420", 100, 0)]
  added = (
    await session.execute(
      text(
        "SELECT sort_order, line_description, dimensions, cost_center, currency FROM journal_entry_lines"
        + " WHERE journal_entry_id = :e AND account_number = '5420'"
      ),
      {"e": entry_id},
    )
  ).one()
  # sort_order continues after the highest remaining line; the description is trimmed; cost_center derives from the bag.
  assert tuple(added) == (2, "Rätt konto", {"1": "10"}, "10", "SEK")
  log = (
    await session.execute(
      text("SELECT struck_lines -> 0 ->> 'account_number', added_lines -> 0 ->> 'account_number', actor FROM journal_entry_rattelse_log WHERE id = :id"),
      {"id": result["log_id"]},
    )
  ).one()
  assert tuple(log) == ("6110", "5420", s.user_id)


async def test_refuses_a_rattelse_that_changes_nothing(session: AsyncSession, s: Seeded) -> None:
  entry_id = await entry(session, s, number=1, lines=(Line("6110", debit_amount=100), Line("1930", credit_amount=100)))
  cost = (await lines_of(session, entry_id))[0][0]
  assert (await refusal(session, s, entry_id, [cost], [line("6110", 100)])).message == "Rättelsen ändrar ingenting."
  # A changed dimensions bag is a change.
  await inline(session, s, entry_id, [cost], [line("6110", 100, dimensions={"6": "P1"})])


async def test_refuses_fewer_than_two_lines_and_an_unbalanced_post_state(session: AsyncSession, s: Seeded) -> None:
  entry_id = await entry(session, s, number=1)
  ids = [r[0] for r in await lines_of(session, entry_id)]
  err = await refusal(session, s, entry_id, ids[:1], [])
  assert err.message.startswith("Verifikationen måste ha minst två rader efter rättelsen.")
  assert (await refusal(session, s, entry_id, ids[1:], [line("3001", credit=500)])).message == (
    "Verifikationen balanserar inte efter rättelsen (debet 1000.00, kredit 500.00)."
  )


async def test_validates_the_replacement_lines(session: AsyncSession, s: Seeded) -> None:
  entry_id = await entry(session, s, number=1)
  revenue = (await lines_of(session, entry_id))[1][0]
  cases = [
    (line("19", credit=1000), 'Ogiltigt kontonummer: "19".'),
    (line("4999", credit=1000), "Kontot 4999 finns inte i kontoplanen."),
    (line("3001", debit=5, credit=5), "En rad kan inte ha både debet och kredit (konto 3001)."),
    (line("3001"), "En rad måste ha ett belopp (konto 3001)."),
    (line("3001", credit=-5), "Belopp kan inte vara negativa (konto 3001)."),
  ]
  for new, message in cases:
    assert (await refusal(session, s, entry_id, [revenue], [new])).message == message


async def test_refuses_lines_of_another_entry_and_a_locked_or_closed_period(session: AsyncSession, s: Seeded) -> None:
  entry_id = await entry(session, s, number=1)
  other = await entry(session, s, number=2)
  foreign_line = (await lines_of(session, other))[0][0]
  err = await refusal(session, s, entry_id, [foreign_line], [line("1930", 1000)])
  assert err.message == "En eller flera rader som ska strykas hör inte till verifikationen."
  await session.execute(
    text("""
      INSERT INTO company_settings (company_id, user_id, bookkeeping_locked_through) VALUES (:c, :u, DATE '2026-06-30')
      ON CONFLICT (company_id) DO UPDATE SET bookkeeping_locked_through = EXCLUDED.bookkeeping_locked_through
    """),
    {"c": s.company_id, "u": s.user_id},
  )
  own = (await lines_of(session, entry_id))[0][0]
  err = await refusal(session, s, entry_id, [own], [line("1930", 1000, line_description="x")])
  assert err.message == "Bokföringen är låst t.o.m. 2026-06-30: använd rättelseverifikat (storno)."
  await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :fp"), {"fp": s.fiscal_period_id})
  err = await refusal(session, s, entry_id, [own], [line("1930", 1000, line_description="x")])
  assert err.message == "Perioden är stängd eller låst: använd rättelseverifikat (storno)."


async def test_refuses_a_storno_and_a_draft(session: AsyncSession, s: Seeded) -> None:
  draft = await entry(session, s, number=1, status="draft")
  err = await refusal(session, s, draft, [], [line("1930", 1), line("3001", credit=1)])
  assert err.message == "Endast bokförda verifikat kan rättas (utkast redigeras direkt)."
  posted = await entry(session, s, number=2)
  storno = await engine.reverse_entry(session, s.company_id, s.user_id, str(posted))
  err = await refusal(session, s, UUID(storno["id"]), [], [line("1930", 1), line("3001", credit=1)])
  assert err.message == "Den här verifikationstypen kan inte rättas radvis: använd dess egen rättelsefunktion."


async def test_keeps_a_bank_anchored_account_matching_the_bank(session: AsyncSession, s: Seeded) -> None:
  entry_id = await entry(session, s, number=1, lines=(Line("1930", debit_amount=1000), Line("1930", credit_amount=200), Line("3001", credit_amount=800)))
  await insert_transaction(session, s.company_id, s.user_id, amount=1000, journal_entry_id=entry_id)
  ids = [r[0] for r in await lines_of(session, entry_id)]
  # Moving the 1930 net away from the bank's 1000 kr is refused...
  err = await refusal(session, s, entry_id, [ids[0], ids[2]], [line("1930", 900), line("3001", credit=700)])
  assert err.message == (
    "Raden mot konto 1930 kan inte ändras så: verifikationen är kopplad till en banktransaktion på 1000.00 kr, och kontots belopp efter"
    + " rättelsen skulle bli 700.00 kr. Rättelsen måste få bankkontot att stämma med banken, annars: använd rättelseverifikat (storno)."
  )
  # ...while striking the wrong contra line on the bank account itself makes it match the bank, and is allowed.
  result = await inline(session, s, entry_id, [ids[1]], [line("3001", credit=200)])
  assert result["total_debit"] == 1000.0


async def test_refuses_a_viewer(session: AsyncSession, s: Seeded) -> None:
  entry_id = await entry(session, s, number=1)
  await session.execute(text("UPDATE company_members SET role = 'viewer' WHERE company_id = :c AND user_id = :u"), {"c": s.company_id, "u": s.user_id})
  with pytest.raises(journal_rpc.RpcError) as caught:
    await journal_rpc.correct_entry_lines_inline(session, s.company_id, entry_id, [], [line("1930", 1), line("3001", credit=1)], s.user_id)
  assert caught.value.message == "Endast användare med skrivbehörighet kan rätta verifikat."
