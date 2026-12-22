"""Port of tests/pg/get_account_gl_lines_for_matching.pg.test.ts against api.reconciliation.gl_lines (the RPC is a
python_service in Fortknox).

The N:1 "lägga på flera" candidates: like get_unlinked_gl_lines, but able to surface already-matched vouchers, each
with how many transactions already settle it ON THE REQUESTED ACCOUNT (#1026). A transaction with no resolvable cash
account counts everywhere, except (20260828220000) on a non-primary account when the voucher is an own-account
transfer and the NULL row's sign contradicts that account's leg.

The historical NULL/sign contradictions the current writer refuses (BANK_ANCHOR_SETTLEMENT_CHANGED) are read the way
Accounted's withHistoricalBankLink read them: the narrowing's and the predicate's `public.transactions` reads pointed at a
pg_temp table holding the historical row, everything else on the ordinary fixture rows.
"""

from collections.abc import Awaitable, Callable
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.reconciliation import candidates
from api.reconciliation.gl_lines import get_account_gl_lines_for_matching
from api.tests.fixtures.pg import Line, Seeded, insert_posted_bank_journal_entry, insert_posted_journal_entry, insert_transaction, refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

D = date.fromisoformat


async def posted(
  session: AsyncSession,
  s: Seeded,
  *,
  entry_date: str,
  source_type: str,
  voucher_number: int,
  amount: Decimal | int = 1000,
  lines: list[tuple[str, Decimal | int, Decimal | int]] | None = None,
) -> UUID:
  """The TS file's insertPostedJournalEntry: lines default to 1930 debit / 2091 credit; a bank_transaction voucher
  gets its own (unlinked) source transaction first."""
  rows = lines or [("1930", amount, 0), ("2091", 0, amount)]
  booked = tuple(Line(account, debit_amount=debit, credit_amount=credit) for account, debit, credit in rows)
  if source_type == "bank_transaction":
    tx = await insert_transaction(session, s.company_id, s.user_id, amount=amount, transaction_date=D(entry_date))
    return await insert_posted_bank_journal_entry(
      session, s, transaction_id=tx, voucher_number=voucher_number, lines=booked, entry_date=D(entry_date), description=f"Test {source_type}"
    )
  return await insert_posted_journal_entry(
    session, s, voucher_number=voucher_number, lines=booked, entry_date=D(entry_date), description=f"Test {source_type}", source_type=source_type
  )


async def cash_account(session: AsyncSession, company_id: UUID, ledger_account: str, *, is_primary: bool = False) -> UUID:
  """insertCashAccount with its isPrimary option (the shared fixture always writes false)."""
  cid = uuid4()
  await session.execute(
    text("""
      INSERT INTO cash_accounts (id, company_id, ledger_account, currency, is_primary, enabled, source)
      VALUES (:id, :c, :l, 'SEK', :p, true, 'manual')
    """),
    {"id": cid, "c": company_id, "l": ledger_account, "p": is_primary},
  )
  return cid


async def rpc(session: AsyncSession, s: Seeded, account: str = "1930", *, include_matched: bool = False) -> list[dict[str, Any]]:
  return await get_account_gl_lines_for_matching(session, s.company_id, account, include_matched=include_matched)


def find(rows: list[dict[str, Any]], entry_id: UUID) -> dict[str, Any] | None:
  return next((r for r in rows if r["journal_entry_id"] == entry_id), None)


def counts(rows: list[dict[str, Any]]) -> dict[UUID, int]:
  return {r["journal_entry_id"]: r["linked_transaction_count"] for r in rows}


type HistoricalRead = Callable[[str], Awaitable[list[dict[str, Any]]]]


async def with_historical_bank_link(
  session: AsyncSession, s: Seeded, *, journal_entry_id: UUID, amount: Decimal | int, on: str, read: Callable[[HistoricalRead], Awaitable[None]]
) -> None:
  """withHistoricalBankLink: the current writer refuses the NULL-account link, so the RPC's read of transactions is
  served from a pg_temp copy holding it; journal, cash and tenant reads stay on the fixture rows."""
  async with refused(session, "BANK_ANCHOR_SETTLEMENT_CHANGED") as refusal:
    await insert_transaction(session, s.company_id, s.user_id, amount=amount, transaction_date=D(on), journal_entry_id=journal_entry_id, cash_account_id=None)
  assert refusal.sqlstate == "PT409"

  with pytest.MonkeyPatch.context() as patch:
    savepoint = await session.begin_nested()
    await session.execute(
      text("""
        CREATE TEMP TABLE historical_transactions ON COMMIT DROP AS
        SELECT id, company_id, journal_entry_id, cash_account_id, amount FROM public.transactions WHERE false
      """)
    )
    # The pointer narrowing reads the bank rows once; the predicate's four link reads plus the 1:N slice remainder the
    # rest.
    for name, reads in (("_CANDIDATE_ENTRIES", 1), ("_CANDIDATE_LINES", 5)):
      statement = getattr(candidates, name)
      assert statement.text.count("public.transactions") == reads
      temp = text(statement.text.replace("public.transactions", "pg_temp.historical_transactions"))
      patch.setattr(candidates, name, temp.bindparams(candidates._ENTRY_IDS) if name == "_CANDIDATE_LINES" else temp)
    await session.execute(
      text("""
        INSERT INTO pg_temp.historical_transactions (id, company_id, journal_entry_id, cash_account_id, amount)
        VALUES (:id, :c, :je, NULL, :a)
      """),
      {"id": uuid4(), "c": s.company_id, "je": journal_entry_id, "a": amount},
    )

    async def query(account: str) -> list[dict[str, Any]]:
      return await rpc(session, s, account)

    await read(query)
    await savepoint.rollback()


class TestNToOneCandidates:
  async def test_returns_already_matched_vouchers_with_link_count_only_when_include_matched(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    # One unmatched voucher, one already settled by TWO transactions (the salary-run-paid-in-two-transfers shape).
    unmatched = await posted(session, s, entry_date="2026-03-15", source_type="bank_transaction", voucher_number=1, amount=1500)
    matched = await posted(session, s, entry_date="2026-03-20", source_type="manual", voucher_number=2, lines=[("1930", 0, 30000), ("2999", 30000, 0)])
    await insert_transaction(session, s.company_id, s.user_id, journal_entry_id=matched)
    await insert_transaction(session, s.company_id, s.user_id, journal_entry_id=matched)

    # Default: parity with get_unlinked_gl_lines: only the unmatched voucher, count 0.
    unmatched_only = await rpc(session, s)
    ids = {r["journal_entry_id"] for r in unmatched_only}
    assert unmatched in ids
    assert matched not in ids
    assert counts(unmatched_only)[unmatched] == 0

    # include_matched: the matched voucher appears too, reporting both links.
    by_id = counts(await rpc(session, s, include_matched=True))
    assert by_id.get(unmatched) == 0
    assert by_id.get(matched) == 2

  async def test_still_excludes_opening_balance_and_storno_even_with_include_matched(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await posted(session, s, entry_date="2026-01-01", source_type="opening_balance", voucher_number=1, amount=50000)
    await posted(session, s, entry_date="2026-05-02", source_type="storno", voucher_number=2, amount=25000)
    bank_entry = await posted(session, s, entry_date="2026-05-03", source_type="bank_transaction", voucher_number=4, amount=1500)

    rows = await rpc(session, s, include_matched=True)
    assert bank_entry in {r["journal_entry_id"] for r in rows}
    assert not [r for r in rows if r["source_type"] == "opening_balance"]
    assert not [r for r in rows if r["source_type"] == "storno"]

  async def test_offers_an_unmatched_correction_and_hides_one_its_bank_row_already_settles(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    # The rebooking half of storno-and-rebook is the LIVE booking of the bank movement (20260923150000).
    unmatched_correction = await posted(session, s, entry_date="2026-05-02", source_type="correction", voucher_number=1, amount=25000)
    matched_correction = await posted(session, s, entry_date="2026-05-04", source_type="correction", voucher_number=2, amount=4000)
    await insert_transaction(session, s.company_id, s.user_id, amount=4000, transaction_date=D("2026-05-04"), journal_entry_id=matched_correction)

    default_ids = {r["journal_entry_id"] for r in await rpc(session, s)}
    assert unmatched_correction in default_ids
    assert matched_correction not in default_ids

    by_id = counts(await rpc(session, s, include_matched=True))
    assert by_id.get(unmatched_correction) == 0
    assert by_id.get(matched_correction) == 1


class TestAccountScopedLinkCount:
  async def test_surfaces_the_unsettled_leg_of_an_own_account_transfer_by_default(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await cash_account(session, s.company_id, "1930")
    acc1940 = await cash_account(session, s.company_id, "1940")
    transfer = await posted(
      session,
      s,
      entry_date="2026-06-26",
      source_type="manual",
      voucher_number=1,
      lines=[("1930", Decimal("2344.16"), 0), ("1940", 0, Decimal("2344.16"))],
    )
    await insert_transaction(
      session, s.company_id, s.user_id, amount=Decimal("-2344.16"), transaction_date=D("2026-06-26"), journal_entry_id=transfer, cash_account_id=acc1940
    )

    # From 1930 the voucher is unmatched: in the default list with a zero link count.
    row1930 = find(await rpc(session, s, "1930"), transfer)
    assert row1930 is not None
    assert row1930["linked_transaction_count"] == 0

    # From 1940 it is settled: hidden by default, visible with the opt-in carrying the link.
    assert find(await rpc(session, s, "1940"), transfer) is None
    on1940 = find(await rpc(session, s, "1940", include_matched=True), transfer)
    assert on1940 is not None and on1940["linked_transaction_count"] == 1

  async def test_keeps_same_account_n_to_1_vouchers_behind_the_include_matched_opt_in(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    acc1930 = await cash_account(session, s.company_id, "1930")
    salary = await posted(session, s, entry_date="2026-06-25", source_type="manual", voucher_number=1, lines=[("1930", 0, 30000), ("2999", 30000, 0)])
    await insert_transaction(
      session, s.company_id, s.user_id, amount=-10000, transaction_date=D("2026-06-25"), journal_entry_id=salary, cash_account_id=acc1930
    )

    assert find(await rpc(session, s, "1930"), salary) is None
    row = find(await rpc(session, s, "1930", include_matched=True), salary)
    assert row is not None and row["linked_transaction_count"] == 1

  async def test_a_transaction_without_a_resolvable_cash_account_settles_every_account(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    legacy = await posted(session, s, entry_date="2026-06-20", source_type="bank_transaction", voucher_number=1, amount=500)
    await insert_transaction(session, s.company_id, s.user_id, amount=500, transaction_date=D("2026-06-20"), journal_entry_id=legacy, cash_account_id=None)

    assert find(await rpc(session, s, "1930"), legacy) is None
    row = find(await rpc(session, s, "1930", include_matched=True), legacy)
    assert row is not None and row["linked_transaction_count"] == 1


async def seed_three_accounts(session: AsyncSession, *, with_primary: bool = True) -> Seeded:
  """1930 (primary) + 1931 + 1940, the three-account shape from the field report."""
  s = await seed_company(session)
  await cash_account(session, s.company_id, "1930", is_primary=with_primary)
  await cash_account(session, s.company_id, "1931")
  await cash_account(session, s.company_id, "1940")
  return s


async def transfer_into_1931(session: AsyncSession, s: Seeded, amount: Decimal) -> UUID:
  """Money moved 1930 -> 1931: debit 1931 / credit 1930."""
  return await posted(session, s, entry_date="2026-01-27", source_type="import", voucher_number=1, lines=[("1931", amount, 0), ("1930", 0, amount)])


AMOUNT = Decimal("2593.75")


class TestDirectionAwareNullLinks:
  async def test_flags_the_transfer_leg_a_sign_contradicting_null_row_cannot_settle(self, session: AsyncSession) -> None:
    s = await seed_three_accounts(session)
    transfer = await transfer_into_1931(session, s, AMOUNT)
    await insert_transaction(
      session, s.company_id, s.user_id, amount=-AMOUNT, transaction_date=D("2026-01-27"), journal_entry_id=transfer, cash_account_id=None
    )

    # Non-primary 1931: the voucher surfaces as unmatched.
    row1931 = find(await rpc(session, s, "1931"), transfer)
    assert row1931 is not None
    assert row1931["linked_transaction_count"] == 0
    # The primary 1930: the NULL row keeps counting, not listed.
    assert find(await rpc(session, s, "1930"), transfer) is None

  async def test_keeps_a_sign_contradicting_null_row_settling_the_primary_card(self, session: AsyncSession) -> None:
    s = await seed_three_accounts(session)
    # Reverse transfer 1931 -> 1930 (debit 1930 / credit 1931), linked only to the 1931-side outflow row (NULL, -):
    # only the primary-account exemption (legacy_null_ok) keeps it settled on 1930.
    reverse = await posted(session, s, entry_date="2026-01-28", source_type="import", voucher_number=3, lines=[("1930", AMOUNT, 0), ("1931", 0, AMOUNT)])

    async def read(query: HistoricalRead) -> None:
      assert find(await query("1930"), reverse) is None
      # On 1931 (non-primary) the same row's sign MATCHES the -net leg: settled.
      assert find(await query("1931"), reverse) is None

    await with_historical_bank_link(session, s, journal_entry_id=reverse, amount=-AMOUNT, on="2026-01-28", read=read)

  async def test_keeps_a_sign_compatible_null_row_settling_the_transfer_leg(self, session: AsyncSession) -> None:
    s = await seed_three_accounts(session)
    transfer = await transfer_into_1931(session, s, AMOUNT)

    async def read(query: HistoricalRead) -> None:
      assert find(await query("1931"), transfer) is None

    await with_historical_bank_link(session, s, journal_entry_id=transfer, amount=AMOUNT, on="2026-01-27", read=read)

  async def test_never_flags_a_single_bank_leg_voucher_over_a_null_link_whatever_the_sign(self, session: AsyncSession) -> None:
    s = await seed_three_accounts(session)
    income = await posted(session, s, entry_date="2026-02-10", source_type="import", voucher_number=2, lines=[("1931", 0, 1200), ("5810", 1200, 0)])

    async def read(query: HistoricalRead) -> None:
      assert find(await query("1931"), income) is None

    await with_historical_bank_link(session, s, journal_entry_id=income, amount=1200, on="2026-02-10", read=read)

  async def test_keeps_full_legacy_behavior_when_the_company_has_no_primary_cash_account(self, session: AsyncSession) -> None:
    s = await seed_three_accounts(session, with_primary=False)
    transfer = await transfer_into_1931(session, s, AMOUNT)
    await insert_transaction(
      session, s.company_id, s.user_id, amount=-AMOUNT, transaction_date=D("2026-01-27"), journal_entry_id=transfer, cash_account_id=None
    )
    assert find(await rpc(session, s, "1931"), transfer) is None

  async def test_applies_the_same_sign_test_to_junction_links_and_to_the_matched_link_count(self, session: AsyncSession) -> None:
    s = await seed_three_accounts(session)
    transfer = await transfer_into_1931(session, s, AMOUNT)
    tx = await insert_transaction(session, s.company_id, s.user_id, amount=-AMOUNT, transaction_date=D("2026-01-27"), cash_account_id=None)
    await session.execute(
      text("""
        INSERT INTO transaction_voucher_links (id, user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
        VALUES (gen_random_uuid(), :u, :c, :t, :je, :a, 'other')
      """),
      {"u": s.user_id, "c": s.company_id, "t": tx, "je": transfer, "a": AMOUNT},
    )

    # Listed, and the sign-contradicting junction link is left out of 1931's link count.
    row = find(await rpc(session, s, "1931", include_matched=True), transfer)
    assert row is not None
    assert row["linked_transaction_count"] == 0
    # On the primary 1930 the same junction link still counts.
    on1930 = find(await rpc(session, s, "1930", include_matched=True), transfer)
    assert on1930 is not None and on1930["linked_transaction_count"] == 1
