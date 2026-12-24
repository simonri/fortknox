"""The relink_stranded_transactions RPC (issue #2835), api.transactions.stranded_relink, ported at the banking gate.

Scenarios from tests/pg/relink-bank-rows-after-sie-import.pg.test.ts's `relink_stranded_transactions` block. That file
row is import_export's (import_export.tests.01, its SIE sweep half needs import_export), so these cases test banking's
port directly; `runAsServiceRole` is the function called with no user in the session context, and its `RAISE ...
USING ERRCODE` refusals are RpcError with the same SQLSTATE.
"""

import json
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry, insert_transaction, seed_company
from api.transactions.bank_booking_state import RpcError
from api.transactions.stranded_relink import relink_stranded_transactions
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ACTOR = {"type": "user", "id": str(uuid4()), "label": "pg-real"}
_UNSET: Any = object()
_voucher = [1000]


async def ledger_entry(session: AsyncSession, owner: Seeded, amount: int, *, source_type: str = "import", on: date = date(2026, 6, 1)) -> UUID:
  """A posted verifikat with one 1930 line: amount > 0 is money in (debit)."""
  _voucher[0] += 1
  a = abs(amount)
  lines = [Line("1930", a, 0), Line("3001", 0, a)] if amount > 0 else [Line("5010", a, 0), Line("1930", 0, a)]
  return await insert_posted_journal_entry(session, owner, voucher_number=_voucher[0], lines=lines, source_type=source_type, entry_date=on)


async def stranded_row(session: AsyncSession, owner: Seeded, amount: int, *, is_business: bool | None = True, currency: str = "SEK") -> UUID:
  tx = await insert_transaction(session, owner.company_id, owner.user_id, amount=Decimal(amount))
  await session.execute(
    text("UPDATE transactions SET is_business = :b, category = 'expense_office', reconciliation_method = 'manual', currency = :cur WHERE id = :id"),
    {"id": tx, "b": is_business, "cur": currency},
  )
  return tx


async def relink(session: AsyncSession, company_id: UUID | None, *, dry_run: bool = True, pair: bool = False, actor: Any = _UNSET) -> list[dict[str, Any]]:
  rows = await relink_stranded_transactions(session, company_id, dry_run, pair, ACTOR if actor is _UNSET else actor, None)
  return [dict(r) for r in rows]


async def anchor(session: AsyncSession, tx: UUID) -> Any:
  return (await session.execute(text("SELECT journal_entry_id FROM transactions WHERE id = :id"), {"id": tx})).scalar_one()


async def test_lists_by_default_then_links_a_unique_pairing_with_a_record_and_never_touches_the_ledger(session: AsyncSession) -> None:
  owner = await seed_company(session)
  entry = await ledger_entry(session, owner, -250)
  row = await stranded_row(session, owner, -250)

  dry = await relink(session, owner.company_id)
  assert [
    {
      k: r[k]
      for k in ("transaction_id", "ledger_account", "lock_state", "competing_rows", "candidate_lines", "outcome", "journal_entry_id", "selected", "relinked")
    }
    for r in dry
  ] == [
    {
      "transaction_id": str(row),
      "ledger_account": "1930",
      "lock_state": "open",
      "competing_rows": 1,
      "candidate_lines": 1,
      "outcome": "unique",
      "journal_entry_id": str(entry),
      "selected": True,
      "relinked": False,
    }
  ]
  assert await anchor(session, row) is None

  written = await relink(session, owner.company_id, dry_run=False)
  assert [(r["transaction_id"], r["relinked"]) for r in written] == [(str(row), True)]
  state = (
    (
      await session.execute(
        text("SELECT is_business, category, reconciliation_method, link_basis, link_evidence, journal_entry_id FROM transactions WHERE id = :id"), {"id": row}
      )
    )
    .mappings()
    .one()
  )
  assert dict(state) == {
    "is_business": True,
    "category": "expense_office",
    "reconciliation_method": "auto_exact",
    "link_basis": "rule_amount_date",
    "link_evidence": {"rule_id": "auto_exact_unique"},
    "journal_entry_id": entry,
  }
  history = (
    (
      await session.execute(
        text("SELECT payload, actor FROM processing_history WHERE event_type = 'BankTransactionStrandedRelinked' AND aggregate_id = :id"), {"id": row}
      )
    )
    .mappings()
    .all()
  )
  assert len(history) == 1
  payload = history[0]["payload"] if isinstance(history[0]["payload"], dict) else json.loads(history[0]["payload"])
  assert payload["issue"] == 2835 and payload["rule"] == "auto_exact_unique"
  assert payload["previous"] == {"journal_entry_id": None, "reconciliation_method": "manual"}
  assert history[0]["actor"]["type"] == "user"

  assert await relink(session, owner.company_id, dry_run=False) == []


async def test_reports_no_counterpart_and_unsupported_currency_without_linking(session: AsyncSession) -> None:
  owner = await seed_company(session)
  await ledger_entry(session, owner, -101, on=date(2026, 6, 2))
  day_off = await stranded_row(session, owner, -101)
  await ledger_entry(session, owner, -107, source_type="storno")
  storno_only = await stranded_row(session, owner, -107)
  await ledger_entry(session, owner, -109)
  eur = await stranded_row(session, owner, -109, currency="EUR")

  written = {r["transaction_id"]: r for r in await relink(session, owner.company_id, dry_run=False, pair=True)}
  assert written[str(day_off)]["outcome"] == "no_counterpart"
  assert written[str(storno_only)]["outcome"] == "no_counterpart"
  assert written[str(eur)]["outcome"] == "unsupported_currency"
  for tx in (day_off, storno_only, eur):
    assert await anchor(session, tx) is None


async def test_leaves_every_guess_to_a_human(session: AsyncSession) -> None:
  owner = await seed_company(session)
  await ledger_entry(session, owner, -201)
  await ledger_entry(session, owner, -201)
  one_row_two_lines = await stranded_row(session, owner, -201)
  await ledger_entry(session, owner, -203)
  await ledger_entry(session, owner, -203)
  beside_open = await stranded_row(session, owner, -203)
  await insert_transaction(session, owner.company_id, owner.user_id, amount=Decimal(-203))

  written = await relink(session, owner.company_id, dry_run=False, pair=True)
  assert sorted(r["transaction_id"] for r in written) == sorted([str(one_row_two_lines), str(beside_open)])
  assert all(r["outcome"] == "ambiguous" and r["journal_entry_id"] is None and not r["relinked"] for r in written)


async def test_pairs_a_balanced_group_only_when_asked_to(session: AsyncSession) -> None:
  owner = await seed_company(session)
  entries = [await ledger_entry(session, owner, 300), await ledger_entry(session, owner, 300)]
  rows = [await stranded_row(session, owner, 300), await stranded_row(session, owner, 300)]

  strict = await relink(session, owner.company_id, dry_run=False)
  assert [(r["outcome"], r["competing_rows"], r["candidate_lines"], r["selected"], r["relinked"]) for r in strict] == [
    ("balanced_group", 2, 2, False, False)
  ] * 2

  paired = await relink(session, owner.company_id, dry_run=False, pair=True)
  assert all(r["relinked"] for r in paired)
  assert sorted([await anchor(session, tx) for tx in rows]) == sorted(entries)


async def test_refuses_without_a_company_and_a_write_without_an_actor(session: AsyncSession) -> None:
  owner = await seed_company(session)
  with pytest.raises(RpcError) as no_company:
    await relink(session, None)
  assert no_company.value.code == "22023"
  with pytest.raises(RpcError) as no_actor:
    await relink(session, owner.company_id, dry_run=False, actor=None)
  assert no_actor.value.code == "22023"
