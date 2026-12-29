"""The relink_stranded_transactions RPC (issue #2835), api.transactions.stranded_relink, ported at the banking gate.

Port of tests/pg/relink-bank-rows-after-sie-import.pg.test.ts's `relink_stranded_transactions` block; its SIE sweep half
is tests/import_export/test_pg_relink_bank_rows_after_sie_import.py. The EXECUTE-grant case is dropped (PLAN 4.1 step 4).
`runAsServiceRole` is the function called with no user in the session context, and its `RAISE ...
USING ERRCODE` refusals are RpcError with the same SQLSTATE.
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  insert_balanced_lines,
  insert_cash_account,
  insert_draft_journal_entry,
  insert_fiscal_period,
  insert_posted_journal_entry,
  insert_transaction,
  seed_company,
)
from api.transactions.bank_booking_state import RpcError
from api.transactions.stranded_relink import relink_stranded_transactions
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ACTOR = {"type": "user", "id": str(uuid4()), "label": "pg-real"}
_UNSET: Any = object()
_voucher = [1000]


async def ledger_entry(
  session: AsyncSession,
  owner: Seeded,
  amount: int | Decimal,
  *,
  source_type: str = "import",
  on: date = date(2026, 6, 1),
  account: str = "1930",
  period: UUID | None = None,
) -> UUID:
  """A posted verifikat with one bank line: amount > 0 is money in (debit)."""
  _voucher[0] += 1
  a = abs(amount)
  lines = [Line(account, a, 0), Line("3001", 0, a)] if amount > 0 else [Line("5010", a, 0), Line(account, 0, a)]
  return await insert_posted_journal_entry(
    session, owner, voucher_number=_voucher[0], lines=lines, source_type=source_type, entry_date=on, fiscal_period_id=period
  )


async def stranded_row(
  session: AsyncSession,
  owner: Seeded,
  amount: int,
  *,
  is_business: bool | None = True,
  is_ignored: bool = False,
  currency: str = "SEK",
  on: date = date(2026, 6, 1),
  cash_account: UUID | None = None,
) -> UUID:
  """The shape the retired hard-delete replace left behind."""
  tx = await insert_transaction(session, owner.company_id, owner.user_id, amount=Decimal(amount), transaction_date=on, cash_account_id=cash_account)
  await session.execute(
    text(
      "UPDATE transactions SET is_business = :b, category = 'expense_office', reconciliation_method = 'manual', "
      "currency = :cur, is_ignored = :ignored WHERE id = :id"
    ),
    {"id": tx, "b": is_business, "cur": currency, "ignored": is_ignored},
  )
  return tx


async def relink(
  session: AsyncSession, company_id: UUID | None, *, dry_run: bool = True, pair: bool = False, actor: Any = _UNSET, correlation_id: UUID | None = None
) -> list[dict[str, Any]]:
  rows = await relink_stranded_transactions(session, company_id, dry_run, pair, ACTOR if actor is _UNSET else actor, correlation_id)
  return [dict(r) for r in rows]


async def anchor(session: AsyncSession, tx: UUID) -> Any:
  return (await session.execute(text("SELECT journal_entry_id FROM transactions WHERE id = :id"), {"id": tx})).scalar_one()


async def recorded_events(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  found = await session.execute(
    text("""SELECT aggregate_id, aggregate_type, company_id, correlation_id, payload, actor FROM processing_history
             WHERE event_type = 'BankTransactionStrandedRelinked' AND company_id = :c"""),
    {"c": company_id},
  )
  return [dict(r) for r in found.mappings()]


async def ledger(session: AsyncSession, company_id: UUID) -> list[Any]:
  """Every verifikat of the company with its lines, as stored."""
  found = await session.execute(
    text("""SELECT to_jsonb(j) - 'updated_at', (SELECT jsonb_agg(to_jsonb(l) ORDER BY l.id) FROM journal_entry_lines l WHERE l.journal_entry_id = j.id)
              FROM journal_entries j WHERE j.company_id = :c ORDER BY j.id"""),
    {"c": company_id},
  )
  return [tuple(r) for r in found]


async def test_lists_by_default_then_links_a_unique_pairing_with_a_record_and_never_touches_the_ledger(session: AsyncSession) -> None:
  owner = await seed_company(session)
  entry = await ledger_entry(session, owner, -250)
  row = await stranded_row(session, owner, -250)
  before = await ledger(session, owner.company_id)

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

  correlation_id = uuid4()
  written = await relink(session, owner.company_id, dry_run=False, correlation_id=correlation_id)
  assert [(r["transaction_id"], r["journal_entry_id"], r["relinked"]) for r in written] == [(str(row), str(entry), True)]
  state = (
    (
      await session.execute(
        text("SELECT is_business, category, reconciliation_method, link_basis, link_evidence, is_ignored, journal_entry_id FROM transactions WHERE id = :id"),
        {"id": row},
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
    "is_ignored": False,
    "journal_entry_id": entry,
  }
  assert await ledger(session, owner.company_id) == before
  assert await recorded_events(session, owner.company_id) == [
    {
      "aggregate_id": row,
      "aggregate_type": "BankTransaction",
      "company_id": owner.company_id,
      "correlation_id": correlation_id,
      "actor": ACTOR,
      "payload": {
        "issue": 2835,
        "rule": "auto_exact_unique",
        "lock_state": "open",
        "previous": {"journal_entry_id": None, "reconciliation_method": "manual"},
        "after": {"journal_entry_id": str(entry), "reconciliation_method": "auto_exact"},
      },
    }
  ]

  # The row is anchored now, so a second write finds nothing.
  assert await relink(session, owner.company_id, dry_run=False) == []


async def test_requires_the_same_signed_amount_date_and_ledger_account_and_a_verifikat_no_bank_row_holds(session: AsyncSession) -> None:
  owner = await seed_company(session)
  company, user = owner.company_id, owner.user_id
  await insert_cash_account(session, company, "1930", is_primary=True)
  card = await insert_cash_account(session, company, "1940")

  await ledger_entry(session, owner, -101, on=date(2026, 6, 2))
  day_off = await stranded_row(session, owner, -101)
  await ledger_entry(session, owner, Decimal("-102.01"))
  ore_off = await stranded_row(session, owner, -102)
  await ledger_entry(session, owner, 103)
  wrong_sign = await stranded_row(session, owner, -103)
  await ledger_entry(session, owner, -104)
  other_account = await stranded_row(session, owner, -104, cash_account=card)
  held = await ledger_entry(session, owner, -105)
  await insert_transaction(session, company, user, amount=-105, journal_entry_id=held)
  held_direct = await stranded_row(session, owner, -105)
  split = await ledger_entry(session, owner, -106)
  holder = await insert_transaction(session, company, user, amount=-500)
  await session.execute(
    text("""INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
            VALUES (:u, :c, :t, :e, -106, 'other')"""),
    {"u": user, "c": company, "t": holder, "e": split},
  )
  held_by_junction = await stranded_row(session, owner, -106)
  await ledger_entry(session, owner, -107, source_type="storno")
  storno_only = await stranded_row(session, owner, -107)
  await insert_balanced_lines(session, await insert_draft_journal_entry(session, owner), 108)
  draft_only = await stranded_row(session, owner, 108)
  await ledger_entry(session, owner, -109)
  eur = await stranded_row(session, owner, -109, currency="EUR")
  # The positive control on the card account.
  card_entry = await ledger_entry(session, owner, -110, account="1940")
  on_card = await stranded_row(session, owner, -110, cash_account=card)

  written = {r["transaction_id"]: r for r in await relink(session, company, dry_run=False, pair=True)}
  for tx in (day_off, ore_off, wrong_sign, other_account, held_direct, held_by_junction, storno_only, draft_only):
    found = written[str(tx)]
    assert (found["outcome"], found["selected"], found["relinked"]) == ("no_counterpart", False, False)
    assert await anchor(session, tx) is None
  assert written[str(other_account)]["ledger_account"] == "1940"
  assert (written[str(eur)]["outcome"], written[str(eur)]["relinked"]) == ("unsupported_currency", False)
  assert await anchor(session, eur) is None
  linked = written[str(on_card)]
  assert (linked["outcome"], linked["ledger_account"], linked["relinked"]) == ("unique", "1940", True)
  assert await anchor(session, on_card) == card_entry


async def test_leaves_every_guess_to_a_human(session: AsyncSession) -> None:
  owner = await seed_company(session)
  await ledger_entry(session, owner, -201)
  await ledger_entry(session, owner, -201)
  one_row_two_lines = await stranded_row(session, owner, -201)
  await ledger_entry(session, owner, -202)
  two_rows = [await stranded_row(session, owner, -202), await stranded_row(session, owner, -202)]
  # The numbers balance, but one of the rows is an open row in Att bokföra.
  await ledger_entry(session, owner, -203)
  await ledger_entry(session, owner, -203)
  beside_open = await stranded_row(session, owner, -203)
  open_row = await insert_transaction(session, owner.company_id, owner.user_id, amount=-203)

  written = await relink(session, owner.company_id, dry_run=False, pair=True)
  stranded = [one_row_two_lines, *two_rows, beside_open]
  assert sorted(r["transaction_id"] for r in written) == sorted(map(str, stranded))
  for r in written:
    assert (r["outcome"], r["journal_entry_id"], r["selected"], r["relinked"]) == ("ambiguous", None, False, False)
  for tx in (*stranded, open_row):
    assert await anchor(session, tx) is None
  assert await recorded_events(session, owner.company_id) == []


async def test_pairs_a_balanced_group_only_when_asked_to(session: AsyncSession) -> None:
  owner = await seed_company(session)
  entries = [await ledger_entry(session, owner, 300), await ledger_entry(session, owner, 300)]
  rows = [await stranded_row(session, owner, 300), await stranded_row(session, owner, 300)]

  strict = await relink(session, owner.company_id, dry_run=False)
  assert [(r["outcome"], r["competing_rows"], r["candidate_lines"], r["selected"], r["relinked"]) for r in strict] == [
    ("balanced_group", 2, 2, False, False)
  ] * 2
  assert [await anchor(session, tx) for tx in rows] == [None, None]

  paired = await relink(session, owner.company_id, dry_run=False, pair=True)
  assert all(r["relinked"] for r in paired)
  assert sorted([await anchor(session, tx) for tx in rows]) == sorted(entries)
  assert [e["payload"]["rule"] for e in await recorded_events(session, owner.company_id)] == ["auto_exact_balanced_group"] * 2


async def test_only_considers_the_stranded_shape_and_only_in_the_named_company(session: AsyncSession) -> None:
  a, b = await seed_company(session), await seed_company(session)
  for amount in (-401, -402, -403):
    await ledger_entry(session, a, amount)
  untriaged = await insert_transaction(session, a.company_id, a.user_id, amount=-401)
  private = await stranded_row(session, a, -402, is_business=False)
  ignored = await stranded_row(session, a, -403, is_ignored=True)
  await ledger_entry(session, b, -404)
  other_company = await stranded_row(session, b, -404)

  assert await relink(session, a.company_id, dry_run=False) == []
  for tx in (untriaged, private, ignored, other_company):
    assert await anchor(session, tx) is None


async def test_links_behind_a_lock_since_the_link_is_not_a_ledger_write(session: AsyncSession) -> None:
  owner = await seed_company(session)
  day = date(2025, 3, 10)
  closed = await insert_fiscal_period(session, owner.user_id, owner.company_id, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31))
  entry = await ledger_entry(session, owner, -500, on=day, period=closed)
  await session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :p"), {"p": closed})
  row = await stranded_row(session, owner, -500, on=day)

  written = await relink(session, owner.company_id, dry_run=False)
  assert [(r["transaction_id"], r["lock_state"], r["relinked"]) for r in written] == [(str(row), "closed", True)]
  assert await anchor(session, row) == entry


async def test_refuses_without_a_company_and_a_write_without_an_actor(session: AsyncSession) -> None:
  owner = await seed_company(session)
  with pytest.raises(RpcError) as no_company:
    await relink(session, None)
  assert no_company.value.code == "22023"
  with pytest.raises(RpcError) as no_actor:
    await relink(session, owner.company_id, dry_run=False, actor=None)
  assert no_actor.value.code == "22023"
