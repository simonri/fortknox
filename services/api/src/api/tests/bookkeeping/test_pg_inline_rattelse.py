"""Port of tests/pg/inline-rattelse.pg.test.ts (migration 20260723210000_verifikat_inline_rattelse and its later
patches): the inline rättelse of posted verifikat (BFL 5 kap 5 § / 9 §).

The mandatory suite:
  1. a GUC-less UPDATE of description/entry_date on a posted entry stays blocked
  2. a GUC-less DELETE of a posted line stays blocked
  3. under the metadata GUC, any non-description/date column change still raises
  4. both RPCs are blocked in closed/locked periods and behind the lock date
  5. the effective line set must balance to the öre and keep >= 2 lines
  6. every rättelse writes an immutable journal_entry_rattelse_log row
  7. the log itself is WORM
  8. role gates (viewer/stranger), cross-tenant reach, structural source types

The two RPCs are api.bookkeeping.journal_rpc.correct_entry_metadata and correct_entry_lines_inline, reached through
the engine. The TS called them on the superuser pool with p_user_id naming the actor; here they run without a
signed-in user and with the same p_user_id. The spoofed-actor case runs as the signed-in viewer (withUserContext). The
GUC cases set the flag with api.common.db.sanctioned inside a savepoint, as the TS did in its own transaction.
"""

from datetime import date, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import engine, journal_rpc
from api.common.db import sanctioned
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.fixtures.pg import (
  Seeded,
  as_user,
  commit_checks,
  insert_cash_account,
  insert_company_member,
  insert_draft_journal_entry,
  insert_transaction,
  insert_user,
  refused,
  seed_company,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)


class Posted:
  def __init__(self, entry_id: UUID, debit_line_id: str, credit_line_id: str) -> None:
    self.entry_id = entry_id
    self.debit_line_id = debit_line_id
    self.credit_line_id = credit_line_id


async def insert_line(session: AsyncSession, entry_id: UUID, account: str, debit: Any, credit: Any, sort_order: int, extra: str = "", values: str = "") -> str:
  return (
    await session.execute(
      text(f"""
        INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, sort_order{extra})
        VALUES (:e, :a, :d, :c, :s{values}) RETURNING id::text
      """),
      {"e": entry_id, "a": account, "d": Decimal(str(debit)), "c": Decimal(str(credit)), "s": sort_order},
    )
  ).scalar_one()


async def set_status_posted(session: AsyncSession, entry_id: UUID) -> None:
  await session.execute(text("UPDATE journal_entries SET status = 'posted' WHERE id = :id"), {"id": entry_id})
  await commit_checks(session)


async def set_bank_origin(session: AsyncSession, entry_id: UUID, company_id: UUID, transaction_ids: list[UUID], ledger: str) -> None:
  await session.execute(
    text("""
      UPDATE journal_entries SET source_id = (CAST(:ids AS uuid[]))[1],
        bank_booking_context = (SELECT jsonb_agg(jsonb_build_object(
          'transaction_id', t.id, 'cash_account_id', t.cash_account_id, 'settlement_account', CAST(:ledger AS text),
          'date', t.date, 'amount', t.amount, 'currency', t.currency) ORDER BY t.id)
          FROM transactions t WHERE t.company_id = :c AND t.id = ANY(CAST(:ids AS uuid[])))
      WHERE id = :e AND company_id = :c
    """),
    {"e": entry_id, "c": company_id, "ids": transaction_ids, "ledger": ledger},
  )


async def insert_posted_entry(
  session: AsyncSession,
  s: Seeded,
  *,
  entry_date: date | None = None,
  voucher_number: int = 1,
  source_type: str = "manual",
  description: str | None = None,
  bank_transaction_id: UUID | None = None,
) -> Posted:
  entry_id = await insert_draft_journal_entry(
    session, s, source_type=source_type, voucher_number=voucher_number, **({"entry_date": entry_date} if entry_date else {})
  )
  if description:
    await session.execute(text("UPDATE journal_entries SET description = :d WHERE id = :id"), {"id": entry_id, "d": description})
  debit = await insert_line(session, entry_id, "5010", 1000, 0, 1)
  credit = await insert_line(session, entry_id, "1930", 0, 1000, 2)
  if bank_transaction_id is not None:
    await set_bank_origin(session, entry_id, s.company_id, [bank_transaction_id], "1930")
  await set_status_posted(session, entry_id)
  return Posted(entry_id, debit, credit)


async def insert_chart_account(session: AsyncSession, company_id: UUID, user_id: UUID, account_number: str) -> None:
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance)
      VALUES (:u, :c, :a, 'Testkonto ' || :a, left(:a, 1)::int, 'expense', 'debit')
      ON CONFLICT DO NOTHING
    """),
    {"u": user_id, "c": company_id, "a": account_number},
  )


async def call_metadata(
  session: AsyncSession, company_id: UUID, entry_id: UUID, description: str | None, entry_date: date | None, actor: UUID
) -> dict[str, Any]:
  return await engine.correct_entry_metadata(session, company_id, str(entry_id), description, entry_date.isoformat() if entry_date else None, actor)


async def call_strike(
  session: AsyncSession, company_id: UUID, entry_id: UUID, strike_ids: list[str], new_lines: list[dict[str, Any]], actor: UUID
) -> dict[str, Any]:
  return await engine.correct_entry_lines_inline(session, company_id, str(entry_id), strike_ids, new_lines, actor)


async def period_bounds(session: AsyncSession, fiscal_period_id: UUID) -> tuple[date, date]:
  row = (await session.execute(text("SELECT period_start, period_end FROM fiscal_periods WHERE id = :id"), {"id": fiscal_period_id})).one()
  return row[0], row[1]


def rpc_refusal(match: str) -> Any:
  return pytest.raises(journal_rpc.RpcError, match=match)


async def rattelse_log(session: AsyncSession, entry_id: UUID, columns: str = "1") -> list[Any]:
  return list((await session.execute(text(f"SELECT {columns} FROM journal_entry_rattelse_log WHERE journal_entry_id = :e"), {"e": entry_id})).mappings().all())


def line(account: str, debit: Any = 0, credit: Any = 0, **extra: Any) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit, **extra}


# ── correct_entry_metadata ────────────────────────────────────────────────────────────────────────────────────────


class TestInlineRattelseMetadata:
  async def test_still_blocks_a_guc_less_description_date_update_on_a_posted_entry(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    posted = await insert_posted_entry(session, s)
    async with refused(session, "immutable"):
      await session.execute(text("UPDATE journal_entries SET description = 'hacked' WHERE id = :id"), {"id": posted.entry_id})

  async def test_corrects_description_and_same_period_date_and_logs_old_new_with_the_actor(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    start, end = await period_bounds(session, s.fiscal_period_id)
    posted = await insert_posted_entry(session, s, entry_date=start, description="Felstavat teext")

    result = await call_metadata(session, s.company_id, posted.entry_id, "Rättad text", end, s.user_id)
    assert result["changed"] is True
    assert result["log_id"]

    entry = (await session.execute(text("SELECT description, entry_date, status FROM journal_entries WHERE id = :id"), {"id": posted.entry_id})).one()
    assert tuple(entry) == ("Rättad text", end, "posted")

    log = await rattelse_log(session, posted.entry_id, "rattelse_type, old_description, new_description, old_entry_date, new_entry_date, actor")
    assert len(log) == 1
    assert log[0]["rattelse_type"] == "metadata"
    assert log[0]["old_description"] == "Felstavat teext"
    assert log[0]["new_description"] == "Rättad text"
    assert log[0]["old_entry_date"] == start
    assert log[0]["new_entry_date"] == end
    assert log[0]["actor"] == s.user_id

  async def test_is_an_idempotent_no_op_no_log_row_when_nothing_changes(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    posted = await insert_posted_entry(session, s, description="Samma text")
    result = await call_metadata(session, s.company_id, posted.entry_id, "Samma text", None, s.user_id)
    assert result["changed"] is False
    assert await rattelse_log(session, posted.entry_id) == []

  async def test_rejects_a_date_outside_the_fiscal_period(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    start, end = await period_bounds(session, s.fiscal_period_id)
    posted = await insert_posted_entry(session, s, entry_date=start)
    with rpc_refusal("inom samma bokföringsperiod"):
      await call_metadata(session, s.company_id, posted.entry_id, None, end + timedelta(days=1), s.user_id)

  async def test_rejects_all_metadata_edits_on_storno_entries(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    posted = await insert_posted_entry(session, s, source_type="storno", voucher_number=8)
    with rpc_refusal("Stornoverifikat kan inte rättas"):
      await call_metadata(session, s.company_id, posted.entry_id, "Omdöpt storno", None, s.user_id)

  async def test_rejects_date_changes_on_opening_balance_year_end_vat_settlement_entries(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    start, end = await period_bounds(session, s.fiscal_period_id)
    posted = await insert_posted_entry(session, s, entry_date=start, source_type="year_end", voucher_number=7)
    with rpc_refusal("kan inte ändras"):
      await call_metadata(session, s.company_id, posted.entry_id, None, end, s.user_id)
    # ...but the description alone is still correctable.
    result = await call_metadata(session, s.company_id, posted.entry_id, "Bokslut, rättad text", None, s.user_id)
    assert result["changed"] is True

  async def test_rejects_metadata_rattelse_in_closed_and_locked_periods_and_behind_the_lock_date(self, session: AsyncSession) -> None:
    closed = await seed_company(session)
    closed_entry = await insert_posted_entry(session, closed)
    await session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :id"), {"id": closed.fiscal_period_id})
    with rpc_refusal("stängd eller låst"):
      await call_metadata(session, closed.company_id, closed_entry.entry_id, "Ny text", None, closed.user_id)

    locked = await seed_company(session)
    locked_entry = await insert_posted_entry(session, locked)
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": locked.fiscal_period_id})
    with rpc_refusal("stängd eller låst"):
      await call_metadata(session, locked.company_id, locked_entry.entry_id, "Ny text", None, locked.user_id)

    lock_dated = await seed_company(session)
    start, end = await period_bounds(session, lock_dated.fiscal_period_id)
    lock_dated_entry = await insert_posted_entry(session, lock_dated, entry_date=start)
    await session.execute(
      text("""
        INSERT INTO company_settings (user_id, company_id, bookkeeping_locked_through) VALUES (:u, :c, :d)
        ON CONFLICT (company_id) DO UPDATE SET bookkeeping_locked_through = EXCLUDED.bookkeeping_locked_through
      """),
      {"u": lock_dated.user_id, "c": lock_dated.company_id, "d": end},
    )
    with rpc_refusal(r"låst t\.o\.m"):
      await call_metadata(session, lock_dated.company_id, lock_dated_entry.entry_id, "Ny text", None, lock_dated.user_id)

  async def test_rejects_viewers_strangers_and_drafts(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    posted = await insert_posted_entry(session, s)

    viewer_id = await insert_user(session)
    await insert_company_member(session, s.company_id, viewer_id, "viewer")
    with rpc_refusal("skrivbehörighet"):
      await call_metadata(session, s.company_id, posted.entry_id, "Som viewer", None, viewer_id)
    with rpc_refusal("skrivbehörighet"):
      await call_metadata(session, s.company_id, posted.entry_id, "Som främling", None, uuid4())

    draft_id = await insert_draft_journal_entry(session, s, voucher_number=99)
    with rpc_refusal("bokförda verifikat"):
      await call_metadata(session, s.company_id, draft_id, "Utkast", None, s.user_id)

  async def test_ignores_a_spoofed_p_user_id_for_jwt_callers_viewer_cannot_act_as_the_owner(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    posted = await insert_posted_entry(session, s)
    viewer_id = await insert_user(session)
    await insert_company_member(session, s.company_id, viewer_id, "viewer")

    # Signed in as the viewer, passing the OWNER's id as p_user_id: the RPC pins the actor to the caller and refuses.
    async with as_user(session, viewer_id, s.company_id):
      with rpc_refusal("skrivbehörighet"):
        await call_metadata(session, s.company_id, posted.entry_id, "Spoofad text", None, s.user_id)

  async def test_never_admits_a_smuggled_non_metadata_change_under_the_guc(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    posted = await insert_posted_entry(session, s)
    async with refused(session, "immutable"):
      async with sanctioned(session, "gnubok.allow_metadata_rattelse"):
        await session.execute(text("UPDATE journal_entries SET description = 'ny text', voucher_number = 4711 WHERE id = :id"), {"id": posted.entry_id})

  async def test_cannot_reach_another_companys_entries(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    posted = await insert_posted_entry(session, a)
    with rpc_refusal("hittades inte"):
      await call_metadata(session, b.company_id, posted.entry_id, "Cross-tenant", None, b.user_id)


# ── correct_entry_lines_inline ────────────────────────────────────────────────────────────────────────────────────


class TestInlineRattelseLines:
  async def test_still_blocks_a_guc_less_delete_of_a_posted_line(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    posted = await insert_posted_entry(session, s)
    async with refused(session, "Cannot DELETE lines of a posted journal entry"):
      await session.execute(text("DELETE FROM journal_entry_lines WHERE id = CAST(:id AS uuid)"), {"id": posted.debit_line_id})

  async def test_strikes_a_line_and_adds_a_balanced_replacement_in_the_same_verifikat_happy_path(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_chart_account(session, s.company_id, s.user_id, "5420")
    posted = await insert_posted_entry(session, s)

    result = await call_strike(
      session, s.company_id, posted.entry_id, [posted.debit_line_id], [line("5420", 1000, 0, line_description="Programvara")], s.user_id
    )
    assert result["struck_count"] == 1
    assert result["added_count"] == 1

    # The struck line is gone from the effective verifikat; the replacement exists with a resolved account_id and a
    # sort_order after the survivors.
    lines = (
      await session.execute(
        text(
          "SELECT account_number, debit_amount, credit_amount, account_id, sort_order FROM journal_entry_lines WHERE journal_entry_id = :e ORDER BY sort_order"
        ),
        {"e": posted.entry_id},
      )
    ).all()
    assert len(lines) == 2
    assert [r.account_number for r in lines] == ["1930", "5420"]
    assert lines[1].account_id
    assert lines[1].debit_amount == 1000

    # Entry still balances and is still posted.
    debit, credit = (
      await session.execute(text("SELECT sum(debit_amount), sum(credit_amount) FROM journal_entry_lines WHERE journal_entry_id = :e"), {"e": posted.entry_id})
    ).one()
    assert (debit, credit) == (1000, 1000)

    # The immutable log row carries the full struck snapshot and the added lines.
    log = await rattelse_log(session, posted.entry_id, "rattelse_type, struck_lines, added_lines, actor")
    assert len(log) == 1
    assert log[0]["rattelse_type"] == "lines"
    assert len(log[0]["struck_lines"]) == 1
    assert log[0]["struck_lines"][0]["account_number"] == "5010"
    assert Decimal(str(log[0]["struck_lines"][0]["debit_amount"])) == 1000
    assert len(log[0]["added_lines"]) == 1
    assert log[0]["added_lines"][0]["account_number"] == "5420"
    assert log[0]["actor"] == s.user_id

  async def test_rejects_an_unbalanced_rattelse_and_rolls_back_atomically(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_chart_account(session, s.company_id, s.user_id, "5420")
    posted = await insert_posted_entry(session, s)
    with rpc_refusal("balanserar inte"):
      await call_strike(session, s.company_id, posted.entry_id, [posted.debit_line_id], [line("5420", 900, 0)], s.user_id)

    # Nothing changed, nothing logged.
    count = (await session.execute(text("SELECT count(*) FROM journal_entry_lines WHERE journal_entry_id = :e"), {"e": posted.entry_id})).scalar_one()
    assert count == 2
    assert await rattelse_log(session, posted.entry_id) == []

  async def test_rejects_a_rattelse_that_leaves_fewer_than_two_lines_or_zeroes_the_verifikat(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    posted = await insert_posted_entry(session, s)
    with rpc_refusal("minst två rader"):
      await call_strike(session, s.company_id, posted.entry_id, [posted.debit_line_id], [], s.user_id)
    with rpc_refusal("minst två rader"):
      await call_strike(session, s.company_id, posted.entry_id, [posted.debit_line_id, posted.credit_line_id], [], s.user_id)

  async def test_rejects_an_empty_rattelse_and_a_strike_plus_identical_re_add(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_chart_account(session, s.company_id, s.user_id, "5010")
    posted = await insert_posted_entry(session, s)
    with rpc_refusal("minst en rad"):
      await call_strike(session, s.company_id, posted.entry_id, [], [], s.user_id)
    with rpc_refusal("ändrar ingenting"):
      await call_strike(session, s.company_id, posted.entry_id, [posted.debit_line_id], [line("5010", 1000, 0)], s.user_id)

  async def test_rejects_strike_ids_from_another_entry_and_accounts_missing_from_the_chart(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    first = await insert_posted_entry(session, s)
    second = await insert_posted_entry(session, s, voucher_number=2)
    with rpc_refusal("hör inte till verifikationen"):
      await call_strike(session, s.company_id, first.entry_id, [second.debit_line_id], [], s.user_id)
    with rpc_refusal("finns inte i kontoplanen"):
      await call_strike(session, s.company_id, first.entry_id, [first.debit_line_id], [line("9999", 1000, 0)], s.user_id)

  async def test_rejects_line_rattelse_on_structural_source_types_and_outside_open_periods(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    year_end = await insert_posted_entry(session, s, source_type="year_end", voucher_number=3)
    with rpc_refusal("kan inte rättas radvis"):
      await call_strike(session, s.company_id, year_end.entry_id, [year_end.debit_line_id], [], s.user_id)

    locked = await seed_company(session)
    locked_entry = await insert_posted_entry(session, locked)
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": locked.fiscal_period_id})
    with rpc_refusal("stängd eller låst"):
      await call_strike(session, locked.company_id, locked_entry.entry_id, [locked_entry.debit_line_id], [], locked.user_id)

  async def test_blocks_striking_foreign_currency_lines_and_doc_attached_lines(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_chart_account(session, s.company_id, s.user_id, "5420")
    entry_id = await insert_draft_journal_entry(session, s, voucher_number=11)
    fx_line = (
      await session.execute(
        text("""
          INSERT INTO journal_entry_lines
            (journal_entry_id, account_number, debit_amount, credit_amount, sort_order, currency, amount_in_currency, exchange_rate)
          VALUES (:e, '5010', 1000, 0, 1, 'EUR', 90, 11.11) RETURNING id::text
        """),
        {"e": entry_id},
      )
    ).scalar_one()
    await insert_line(session, entry_id, "1930", 0, 1000, 2)
    await set_status_posted(session, entry_id)

    with rpc_refusal("utländsk valuta"):
      await call_strike(session, s.company_id, entry_id, [fx_line], [line("5420", 1000, 0)], s.user_id)

    await session.execute(
      text("""
        INSERT INTO document_attachments (user_id, company_id, journal_entry_id, journal_entry_line_id, storage_path, file_name, sha256_hash)
        VALUES (:u, :c, :e, CAST(:l AS uuid), 'test/underlag.pdf', 'kvitto.pdf', repeat('a', 64))
      """),
      {"u": s.user_id, "c": s.company_id, "e": entry_id, "l": fx_line},
    )
    with rpc_refusal("utländsk valuta|kopplat underlag"):
      await call_strike(session, s.company_id, entry_id, [fx_line], [line("5420", 1000, 0)], s.user_id)

  async def test_protects_the_bank_side_of_transaction_linked_entries_but_allows_contra_side_fixes(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_chart_account(session, s.company_id, s.user_id, "5420")
    await insert_chart_account(session, s.company_id, s.user_id, "1930")
    tx_id = await insert_transaction(session, s.company_id, s.user_id, transaction_date=date(2026, 2, 10), amount=-1000)
    posted = await insert_posted_entry(session, s, source_type="bank_transaction", bank_transaction_id=tx_id)
    await session.execute(text("UPDATE transactions SET journal_entry_id = :e, is_business = true WHERE id = :t"), {"t": tx_id, "e": posted.entry_id})

    # Changing the 1930 net is refused: the bank feed amount is immutable.
    with rpc_refusal("kopplad till en banktransaktion"):
      await call_strike(session, s.company_id, posted.entry_id, [posted.credit_line_id], [line("1930", 0, 900), line("5420", 0, 100)], s.user_id)

    # The contra side (wrong expense account) is exactly the reconciliation use case and stays correctable.
    result = await call_strike(session, s.company_id, posted.entry_id, [posted.debit_line_id], [line("5420", 1000, 0)], s.user_id)
    assert result["struck_count"] == 1

    # A net-preserving strike + re-add on the bank line (description fix) is allowed, and counts as a real change
    # thanks to the description-aware no-op comparison.
    result = await call_strike(
      session, s.company_id, posted.entry_id, [posted.credit_line_id], [line("1930", 0, 1000, line_description="Rättad text")], s.user_id
    )
    assert result["struck_count"] == 1

  async def test_allows_a_bank_side_strike_that_makes_the_19xx_net_equal_the_linked_bank_amount(self, session: AsyncSession) -> None:
    # 20260819092408_inline_rattelse_bank_anchor: the bank-side guard is anchored to the linked bank amount, not to
    # the pre-state. A +10 874,81 deposit booked as 1930 D / 1930 K (the credit should have been 2970), so the 1930
    # net was 0 and the only rättelse that makes the entry match the feed was refused.
    s = await seed_company(session)
    await insert_chart_account(session, s.company_id, s.user_id, "1930")
    await insert_chart_account(session, s.company_id, s.user_id, "2970")
    entry_id = await insert_draft_journal_entry(session, s, source_type="bank_transaction", voucher_number=21)
    await insert_line(session, entry_id, "1930", "10874.81", 0, 1)
    wrong = (
      await session.execute(
        text("""
          INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, sort_order, line_description)
          VALUES (:e, '1930', 0, 10874.81, 2, 'Förutbetalda intäkter') RETURNING id::text
        """),
        {"e": entry_id},
      )
    ).scalar_one()
    tx_id = await insert_transaction(session, s.company_id, s.user_id, transaction_date=date(2026, 2, 10), amount=Decimal("10874.81"))
    await set_bank_origin(session, entry_id, s.company_id, [tx_id], "1930")
    await set_status_posted(session, entry_id)
    await session.execute(text("UPDATE transactions SET journal_entry_id = :e, is_business = true WHERE id = :t"), {"t": tx_id, "e": entry_id})

    # Moving the 1930 net somewhere that is NOT the bank amount is still refused, and the message carries both.
    with rpc_refusal(r"kopplad till en banktransaktion på 10874\.81 kr.*5874\.81 kr"):
      await call_strike(session, s.company_id, entry_id, [wrong], [line("1930", 0, 5000), line("2970", 0, 5874.81)], s.user_id)

    # Striking the wrong 1930 K line and re-adding it on 2970 takes the 1930 net from 0 to +10 874,81 = the deposit.
    result = await call_strike(session, s.company_id, entry_id, [wrong], [line("2970", 0, 10874.81, line_description="Förutbetalda intäkter")], s.user_id)
    assert result["struck_count"] == 1
    assert result["added_count"] == 1

    after = (
      await session.execute(
        text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :e ORDER BY sort_order"), {"e": entry_id}
      )
    ).all()
    assert [tuple(r) for r in after] == [("1930", Decimal("10874.81"), 0), ("2970", 0, Decimal("10874.81"))]

    # Now that the bank side matches the feed, moving it again is refused: the anchor is the feed, not the pre-state.
    bank_line = (
      await session.execute(text("SELECT id::text FROM journal_entry_lines WHERE journal_entry_id = :e AND account_number = '1930'"), {"e": entry_id})
    ).scalar_one()
    with rpc_refusal("kopplad till en banktransaktion"):
      await call_strike(session, s.company_id, entry_id, [bank_line], [line("1930", 10000, 0), line("2970", 874.81, 0)], s.user_id)

  async def test_anchors_split_linked_entries_by_allocated_amount_on_the_transaction_cash_account_once_per_transaction(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_chart_account(session, s.company_id, s.user_id, "1940")
    await insert_chart_account(session, s.company_id, s.user_id, "3010")
    cash_account_id = await insert_cash_account(session, s.company_id, "1940")
    entry_id = await insert_draft_journal_entry(session, s, source_type="bank_transaction", voucher_number=22)
    # Two deposits (600 + 400) on the 1940 cash account, booked as 1940 D 1000 / 1940 K 1000: the contra line landed
    # on the bank account.
    await insert_line(session, entry_id, "1940", 1000, 0, 1)
    wrong = await insert_line(session, entry_id, "1940", 0, 1000, 2)
    tx_ids = list(
      (
        await session.execute(
          text("""
            INSERT INTO transactions (user_id, company_id, date, description, amount, cash_account_id, is_business, journal_entry_id)
            VALUES (:u, :c, '2026-02-10', 'Swish 1', 600, :cash, true, NULL), (:u, :c, '2026-02-10', 'Swish 2', 400, :cash, true, NULL)
            RETURNING id
          """),
          {"u": s.user_id, "c": s.company_id, "cash": cash_account_id},
        )
      ).scalars()
    )
    await set_bank_origin(session, entry_id, s.company_id, tx_ids, "1940")
    await set_status_posted(session, entry_id)
    await session.execute(text("UPDATE transactions SET journal_entry_id = :e WHERE id = :t"), {"t": tx_ids[1], "e": entry_id})
    # Both transactions carry split links; the second ALSO has the direct FK (the 1:1 bulk-book shape). Counting it
    # twice would make the anchor 1 400 and wrongly refuse the fix below.
    for tx_id in tx_ids:
      await session.execute(
        text("""
          INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
          VALUES (:u, :c, :t, :e, (SELECT amount FROM transactions WHERE id = :t), 'bank_line')
        """),
        {"u": s.user_id, "c": s.company_id, "t": tx_id, "e": entry_id},
      )

    # Partial move: 1940 would end at 400, not 1 000. Refused with the amounts.
    with rpc_refusal(r"banktransaktion på 1000\.00 kr.*400\.00 kr"):
      await call_strike(session, s.company_id, entry_id, [wrong], [line("1940", 0, 600), line("3010", 0, 400)], s.user_id)

    # Full move: 1940 net 0 -> 1 000 = 600 + 400. Allowed.
    result = await call_strike(session, s.company_id, entry_id, [wrong], [line("3010", 0, 1000)], s.user_id)
    assert result["struck_count"] == 1

  async def test_keeps_the_journal_entry_rattelse_log_immutable(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_chart_account(session, s.company_id, s.user_id, "5420")
    posted = await insert_posted_entry(session, s)
    await call_strike(session, s.company_id, posted.entry_id, [posted.debit_line_id], [line("5420", 1000, 0)], s.user_id)

    log_id = (await session.execute(text("SELECT id FROM journal_entry_rattelse_log WHERE journal_entry_id = :e"), {"e": posted.entry_id})).scalar_one()
    async with refused(session, "oföränderlig"):
      await session.execute(text("UPDATE journal_entry_rattelse_log SET actor = NULL WHERE id = :id"), {"id": log_id})
    async with refused(session, "oföränderlig"):
      await session.execute(text("DELETE FROM journal_entry_rattelse_log WHERE id = :id"), {"id": log_id})

  async def test_leaves_the_gnubok_allow_delete_bulk_delete_path_unaffected(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    posted = await insert_posted_entry(session, s)
    # The TS deleted in its own transaction and rolled it back; a savepoint rolled back does the same here.
    savepoint = await session.begin_nested()
    async with sanctioned(session, "gnubok.allow_delete"):
      await session.execute(text("DELETE FROM journal_entry_lines WHERE id = CAST(:id AS uuid)"), {"id": posted.debit_line_id})
      await session.execute(text("DELETE FROM journal_entries WHERE id = :id"), {"id": posted.entry_id})
    await savepoint.rollback()
