"""Port of tests/pg/kontantmetod-cutoff-per-invoice.pg.test.ts (20261018131100, 20261018131120, #3440): the kontantmetod
year end as årsomföring, one year_end verifikat per open invoice, marked per invoice and linked to it.

Covers the marker table and its guard (a, b), the atomic marker-and-link RPC (c, the Python port
api.bookkeeping.kontantmetod_cutoff.record_kontantmetod_cutoff_link), the storno trigger (f) and the link's integrity: one
posted carry per invoice, the link restored with a carry whose storno delete_last_voucher deletes, the link of a posted
carry locked against a hand edit, a posted carry never deleted, and the storno test narrowed to payments after the carry.
The payment-row and cash-entry guards (d, e) are in test_pg_kontantmetod_carried_settlement_guard.py.

Dropped: 'keeps the table append-only and the RPC closed to anon', all table and EXECUTE grants (PLAN 4.1 step 4: no
database roles). The retired vändning marker is refused only for Supabase's client roles, so its case is a strict xfail
(FOLLOWUPS, closing, as in test_pg_kontantmetod_cutoff_unique.py)."""

import asyncio
from collections.abc import Iterator, Sequence
from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import engine
from api.bookkeeping.journal_rpc import RpcError
from api.common.db import sanctioned
from api.tests.fixtures.kontantmetod_carry import (
  PERIOD_END,
  CashCompany,
  carry_customer_invoice,
  carry_supplier_invoice,
  entry_status,
  insert_customer_invoice,
  insert_invoice_payment_row,
  insert_supplier_invoice,
  insert_supplier_payment_row,
  invoice_link,
  live_carry,
  mark_reversed,
  marker_kinds,
  next_seq,
  post_carry,
  post_storno,
  record_link,
  seed_cash_company,
  storno_entry,
  supplier_invoice_link,
)
from api.tests.fixtures.pg import DEFAULT_LINES, Line, as_user, insert_posted_journal_entry, refused, scalar
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

pytestmark = pytest.mark.asyncio

INVOICE_REF_CHECK = "kontantmetod_cutoff_entries_invoice_ref_check"


async def insert_marker(
  session: AsyncSession, company: CashCompany, kind: str, entry_id: UUID, invoice_id: UUID | None = None, supplier_invoice_id: UUID | None = None
) -> None:
  await session.execute(
    text("""
      INSERT INTO kontantmetod_cutoff_entries (company_id, fiscal_period_id, kind, journal_entry_id, invoice_id, supplier_invoice_id)
      VALUES (:c, :fp, :kind, :e, :i, :s)
    """),
    {"c": company.company_id, "fp": company.fiscal_period_id, "kind": kind, "e": entry_id, "i": invoice_id, "s": supplier_invoice_id},
  )


async def post_entry(
  session: AsyncSession,
  company: CashCompany,
  day: date,
  description: str,
  source_type: str,
  source_id: UUID | None,
  lines: Sequence[Line] = DEFAULT_LINES,
  *,
  correction_of_id: UUID | None = None,
) -> UUID:
  return await insert_posted_journal_entry(
    session,
    company.seeded,
    fiscal_period_id=company.next_period_id if day > PERIOD_END else company.fiscal_period_id,
    voucher_number=next_seq() % 1_000_000_000,
    entry_date=day,
    description=description,
    source_type=source_type,
    source_id=source_id,
    lines=lines,
    correction_of_id=correction_of_id,
  )


class TestPerInvoiceCarryMarkerGuardRefusals:
  """(a, b)"""

  async def test_refuses_a_per_invoice_marker_on_a_verifikat_that_is_not_a_year_end_entry(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    entry_id = await post_carry(session, company, source_type="manual", source_id=None)

    async with refused(session, "must reference a year_end journal entry"):
      await record_link(session, company, journal_entry_id=entry_id, invoice_id=invoice_id)
    assert await invoice_link(session, invoice_id) is None
    assert await marker_kinds(session, company.company_id) == []

  async def test_refuses_a_carry_not_dated_on_period_end(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    entry_id = await post_carry(session, company, entry_date=date(2026, 12, 30))

    async with refused(session, "dated on the closed period's last day"):
      await record_link(session, company, journal_entry_id=entry_id, invoice_id=invoice_id)
    assert await invoice_link(session, invoice_id) is None

  async def test_refuses_a_carry_anchored_to_another_period(self, session: AsyncSession) -> None:
    # source_id names the 2027 period while the marker claims 2026.
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    entry_id = await post_carry(session, company, source_id=company.next_period_id)

    async with refused(session, "anchored to the closed period"):
      await record_link(session, company, journal_entry_id=entry_id, invoice_id=invoice_id)

  async def test_refuses_an_invoice_of_another_company(self, session: AsyncSession) -> None:
    company, other = await seed_cash_company(session), await seed_cash_company(session)
    foreign_invoice = await insert_customer_invoice(session, other)
    entry_id = await post_carry(session, company)

    # Through the RPC the other company's row is simply not found ...
    result = await record_link(session, company, journal_entry_id=entry_id, invoice_id=foreign_invoice)
    assert (result["ok"], result["code"]) == (False, "CUTOFF_INVOICE_NOT_FOUND")
    # ... and a direct marker INSERT naming it is refused by the guard.
    async with refused(session, "invoice in the same company"):
      await insert_marker(session, company, "receivable_invoice", entry_id, foreign_invoice)

  async def test_refuses_an_invoice_dated_after_period_end(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company, invoice_date=date(2027, 1, 2))
    entry_id = await post_carry(session, company)

    async with refused(session, "after the closed period ending"):
      await record_link(session, company, journal_entry_id=entry_id, invoice_id=invoice_id)

  async def test_refuses_a_carry_without_the_receivable_or_payable_leg(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    supplier_invoice_id = await insert_supplier_invoice(session, company)
    # A cash-shaped verifikat: no 1510, no 2440.
    no_receivable = await post_carry(
      session, company, lines=(Line("1930", debit_amount=1250), Line("3001", credit_amount=1000), Line("2611", credit_amount=250))
    )
    no_payable = await post_carry(
      session, company, supplier=True, lines=(Line("6110", debit_amount=400), Line("2641", debit_amount=100), Line("1930", credit_amount=500))
    )

    async with refused(session, "must hold its 151x debit leg"):
      await record_link(session, company, journal_entry_id=no_receivable, invoice_id=invoice_id)
    async with refused(session, "must hold its 244x credit leg"):
      await record_link(session, company, journal_entry_id=no_payable, supplier_invoice_id=supplier_invoice_id)

  async def test_takes_a_credit_note_on_the_opposite_side_and_only_there(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    original = await insert_customer_invoice(session, company)
    credit_note = await insert_customer_invoice(session, company, subtotal=-200, vat=-50, credited_invoice_id=original)
    debit_shaped = await post_carry(session, company)
    credit_shaped = await post_carry(session, company, lines=(Line("3001", debit_amount=200), Line("2611", debit_amount=50), Line("1510", credit_amount=250)))

    async with refused(session, "must hold its 151x credit leg"):
      await record_link(session, company, journal_entry_id=debit_shaped, invoice_id=credit_note)
    result = await record_link(session, company, journal_entry_id=credit_shaped, invoice_id=credit_note)
    assert (result["ok"], result["kind"]) == (True, "receivable_invoice")

    supplier_original = await insert_supplier_invoice(session, company)
    supplier_credit = await insert_supplier_invoice(session, company, subtotal=400, vat=100, is_credit_note=True, credited_invoice_id=supplier_original)
    supplier_credit_shaped = await post_carry(
      session, company, supplier=True, lines=(Line("2440", debit_amount=500), Line("6110", credit_amount=400), Line("2641", credit_amount=100))
    )
    result = await record_link(session, company, journal_entry_id=supplier_credit_shaped, supplier_invoice_id=supplier_credit)
    assert (result["ok"], result["kind"]) == (True, "payable_invoice")

  async def test_refuses_a_carry_that_is_not_posted(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    entry_id = await post_carry(session, company)
    await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :e"), {"e": entry_id})

    async with refused(session, "requires a posted verifikat"):
      await record_link(session, company, journal_entry_id=entry_id, invoice_id=invoice_id)

  async def test_refuses_a_marker_for_an_invoice_linked_to_another_verifikat(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    elsewhere = await post_carry(session, company)
    await session.execute(text("UPDATE invoices SET journal_entry_id = :e WHERE id = :i"), {"e": elsewhere, "i": invoice_id})
    entry_id = await post_carry(session, company)

    async with refused(session, "already linked to verifikat"):
      await insert_marker(session, company, "receivable_invoice", entry_id, invoice_id)

  async def test_ties_kind_and_invoice_reference_together(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    supplier_invoice_id = await insert_supplier_invoice(session, company)
    entry_id = await post_carry(session, company)

    # receivable_invoice naming a supplier invoice as well. (The guard runs first and proves the customer side, so the
    # CHECK is what refuses.)
    async with refused(session, INVOICE_REF_CHECK):
      await insert_marker(session, company, "receivable_invoice", entry_id, invoice_id, supplier_invoice_id)
    # A legacy kind naming an invoice.
    async with refused(session, INVOICE_REF_CHECK):
      await insert_marker(session, company, "receivable", entry_id, invoice_id)
    # An unknown kind fails both CHECKs; either may be reported first.
    async with refused(session, "kontantmetod_cutoff_entries_(kind|invoice_ref)_check"):
      await insert_marker(session, company, "receivable_carry", entry_id, invoice_id)

  @pytest.mark.xfail(
    strict=True,
    reason="the guard refuses only Supabase's client roles, which Fortknox does not have (PLAN 4.1 step 4; FOLLOWUPS, closing)",
  )
  async def test_refuses_a_new_vandning_marker_from_the_api_roles(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    entry_id = await post_carry(
      session,
      company,
      entry_date=date(2027, 1, 1),
      fiscal_period_id=company.next_period_id,
      lines=(Line("1510", credit_amount=1250), Line("3001", debit_amount=1000), Line("2611", debit_amount=250)),
    )

    async with as_user(session, company.user_id, company.company_id):
      async with refused(session, "vändning markers are retired"):
        await insert_marker(session, company, "receivable_reversal", entry_id)
    async with refused(session, "vändning markers are retired"):
      await insert_marker(session, company, "payable_reversal", entry_id)


class TestPerInvoiceCarryMarkerLegacyKinds:
  async def test_still_takes_a_legacy_receivable_marker_from_a_member_session(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    entry_id = await post_entry(session, company, PERIOD_END, "Kundfordringar vid bokslut (kontantmetoden)", "year_end", company.fiscal_period_id)

    async with as_user(session, company.user_id, company.company_id):
      await insert_marker(session, company, "receivable", entry_id)
      assert await marker_kinds(session, company.company_id) == ["receivable"]

  async def test_keeps_a_carried_invoice_from_being_deleted_while_its_marker_exists(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    await carry_customer_invoice(session, company, invoice_id)

    async with refused(session, "foreign key|violates"):
      await session.execute(text("DELETE FROM invoices WHERE id = :i"), {"i": invoice_id})


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "cutoff_per_invoice") as url:
    yield url


class TestRecordKontantmetodCutoffLink:
  """(c)"""

  async def test_writes_the_marker_and_the_link_together_from_a_member_session(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    entry_id = await post_carry(session, company)

    async with as_user(session, company.user_id, company.company_id):
      result = await record_link(session, company, journal_entry_id=entry_id, invoice_id=invoice_id)
      assert (result["ok"], result["kind"], result["journal_entry_id"]) == (True, "receivable_invoice", str(entry_id))
      assert await invoice_link(session, invoice_id) == entry_id
      markers = await session.execute(
        text("SELECT kind, invoice_id, fiscal_period_id FROM kontantmetod_cutoff_entries WHERE journal_entry_id = :e"), {"e": entry_id}
      )
      assert [tuple(row) for row in markers] == [("receivable_invoice", invoice_id, company.fiscal_period_id)]

  async def test_links_a_supplier_invoice_through_registration_journal_entry_id_without_a_user(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    supplier_invoice_id = await insert_supplier_invoice(session, company)
    entry_id = await post_carry(session, company, supplier=True)

    result = await record_link(session, company, journal_entry_id=entry_id, supplier_invoice_id=supplier_invoice_id)

    assert (result["ok"], result["kind"]) == (True, "payable_invoice")
    assert await supplier_invoice_link(session, supplier_invoice_id) == entry_id
    assert await live_carry(session, None, supplier_invoice_id) == [entry_id]

  async def test_answers_already_linked_on_a_second_carry_and_writes_no_marker(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    first = await carry_customer_invoice(session, company, invoice_id)
    second = await post_carry(session, company)

    result = await record_link(session, company, journal_entry_id=second, invoice_id=invoice_id)

    assert result == {"ok": False, "code": "CUTOFF_INVOICE_ALREADY_LINKED", "details": {"journal_entry_id": str(first)}}
    assert await invoice_link(session, invoice_id) == first
    assert await marker_kinds(session, company.company_id) == ["receivable_invoice"]

  async def test_refuses_a_call_naming_both_sides_or_neither(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    supplier_invoice_id = await insert_supplier_invoice(session, company)
    entry_id = await post_carry(session, company)

    both = await record_link(session, company, journal_entry_id=entry_id, invoice_id=invoice_id, supplier_invoice_id=supplier_invoice_id)
    assert (both["ok"], both["code"]) == (False, "CUTOFF_LINK_INVALID_INPUT")
    neither = await record_link(session, company, journal_entry_id=entry_id)
    assert (neither["ok"], neither["code"]) == (False, "CUTOFF_LINK_INVALID_INPUT")

  async def test_serialises_two_racing_carries_of_one_invoice_one_links_the_other_is_told(self, scratch_url: str) -> None:
    db = create_async_engine(scratch_url)
    sessions = async_sessionmaker(db, expire_on_commit=False)
    try:
      async with sessions.begin() as setup:
        company = await seed_cash_company(setup)
        invoice_id = await insert_customer_invoice(setup, company)
        carry_a = await post_carry(setup, company)
        carry_b = await post_carry(setup, company)

      async def link_b() -> Any:
        async with sessions.begin() as b:
          return await record_link(b, company, journal_entry_id=carry_b, invoice_id=invoice_id)

      async with asyncio.timeout(30):
        async with sessions.begin() as a:
          assert (await record_link(a, company, journal_entry_id=carry_a, invoice_id=invoice_id))["ok"]
          # Blocks on the FOR UPDATE until A commits, then sees A's link.
          pending = asyncio.create_task(link_b())
          await asyncio.sleep(0.2)
          assert not pending.done()
        second = await pending
      assert (second["ok"], second.get("code")) == (False, "CUTOFF_INVOICE_ALREADY_LINKED")

      async with sessions() as check:
        assert await invoice_link(check, invoice_id) == carry_a
        assert await marker_kinds(check, company.company_id) == ["receivable_invoice"]
    finally:
      await db.dispose()


class TestStornoOfACarry:
  """(f)"""

  async def test_releases_the_link_on_a_storno_dated_period_end_and_keeps_the_marker(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    supplier_invoice_id = await insert_supplier_invoice(session, company)
    carry = await carry_customer_invoice(session, company, invoice_id)
    supplier_carry = await carry_supplier_invoice(session, company, supplier_invoice_id)

    await storno_entry(session, company, carry)
    await storno_entry(session, company, supplier_carry)

    assert await entry_status(session, carry) == "reversed"
    assert await invoice_link(session, invoice_id) is None
    assert await supplier_invoice_link(session, supplier_invoice_id) is None
    assert await marker_kinds(session, company.company_id) == ["payable_invoice", "receivable_invoice"]
    assert await live_carry(session, invoice_id, None) == []
    assert await live_carry(session, None, supplier_invoice_id) == []

    # The invoice is a plain kontantmetod invoice again: a re-run carries it.
    rerun = await post_carry(session, company)
    assert (await record_link(session, company, journal_entry_id=rerun, invoice_id=invoice_id))["ok"]
    assert await live_carry(session, invoice_id, None) == [rerun]

  async def test_refuses_a_storno_dated_outside_the_carry_date_in_either_year(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    carry = await carry_customer_invoice(session, company, invoice_id)

    same_year = await post_storno(session, company, carry, on=date(2026, 12, 30))
    async with refused(session, "CUTOFF_CARRY_REVERSAL_DATE"):
      await mark_reversed(session, carry, same_year)
    next_year = await post_storno(session, company, carry, on=date(2027, 1, 1), fiscal_period_id=company.next_period_id)
    async with refused(session, "CUTOFF_CARRY_REVERSAL_DATE"):
      await mark_reversed(session, carry, next_year)

    assert await entry_status(session, carry) == "posted"
    assert await invoice_link(session, invoice_id) == carry

  async def test_refuses_while_the_invoice_has_a_payment_row(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    supplier_invoice_id = await insert_supplier_invoice(session, company)
    carry = await carry_customer_invoice(session, company, invoice_id)
    supplier_carry = await carry_supplier_invoice(session, company, supplier_invoice_id)
    await insert_invoice_payment_row(session, company, invoice_id, date(2027, 2, 1), 500)
    await insert_supplier_payment_row(session, company, supplier_invoice_id, date(2027, 2, 1), 200)

    storno = await post_storno(session, company, carry)
    async with refused(session, "KONTANTMETOD_CARRY_HAS_SETTLEMENTS"):
      await mark_reversed(session, carry, storno)
    supplier_storno = await post_storno(session, company, supplier_carry)
    async with refused(session, "KONTANTMETOD_CARRY_HAS_SETTLEMENTS"):
      await mark_reversed(session, supplier_carry, supplier_storno)

    assert await invoice_link(session, invoice_id) == carry
    assert await supplier_invoice_link(session, supplier_invoice_id) == supplier_carry

  async def test_refuses_while_a_credit_note_against_the_invoice_has_a_posted_verifikat(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    carry = await carry_customer_invoice(session, company, invoice_id)
    credit_note = await insert_customer_invoice(session, company, subtotal=-1000, vat=-250, invoice_date=date(2027, 3, 10), credited_invoice_id=invoice_id)
    credit_entry = await post_entry(
      session,
      company,
      date(2027, 3, 10),
      "Kreditfaktura",
      "credit_note",
      credit_note,
      (Line("3001", debit_amount=1000), Line("2611", debit_amount=250), Line("1510", credit_amount=1250)),
    )
    await session.execute(text("UPDATE invoices SET journal_entry_id = :e WHERE id = :i"), {"e": credit_entry, "i": credit_note})

    storno = await post_storno(session, company, carry)
    async with refused(session, "KONTANTMETOD_CARRY_HAS_SETTLEMENTS"):
      await mark_reversed(session, carry, storno)
    assert await invoice_link(session, invoice_id) == carry

  async def test_refuses_when_a_rattelse_of_the_carry_is_posted(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    carry = await carry_customer_invoice(session, company, invoice_id)

    # correct_entry posts its storno and its correction before the CAS.
    storno = await post_storno(session, company, carry)
    await post_entry(
      session,
      company,
      PERIOD_END,
      "Rättelse: kundfaktura",
      "correction",
      None,
      (Line("1510", debit_amount=1000), Line("3001", credit_amount=800), Line("2611", credit_amount=200)),
      correction_of_id=carry,
    )

    async with refused(session, "CUTOFF_CARRY_CORRECTION_REFUSED"):
      await mark_reversed(session, carry, storno)
    assert await entry_status(session, carry) == "posted"
    assert await invoice_link(session, invoice_id) == carry

  async def test_refuses_to_cancel_a_live_carry_even_through_the_cleanup_flag(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    carry = await carry_customer_invoice(session, company, invoice_id)

    async with refused(session, "KONTANTMETOD_CARRY_CANCEL_REFUSED"):
      async with sanctioned(session, "gnubok.allow_posted_cancel"):
        await session.execute(text("UPDATE journal_entries SET status = 'cancelled' WHERE id = :e"), {"e": carry})
    assert await entry_status(session, carry) == "posted"

  async def test_leaves_a_legacy_aggregate_cut_off_storno_alone(self, session: AsyncSession) -> None:
    # No per-invoice marker: the trigger does nothing, whatever the date.
    company = await seed_cash_company(session)
    legacy = await post_entry(
      session,
      company,
      PERIOD_END,
      "Kundfordringar vid bokslut (kontantmetoden)",
      "year_end",
      company.fiscal_period_id,
      (Line("1510", debit_amount=1250), Line("2618", credit_amount=250), Line("3001", credit_amount=1000)),
    )
    await insert_marker(session, company, "receivable", legacy)

    await storno_entry(session, company, legacy, on=date(2026, 12, 30))
    assert await entry_status(session, legacy) == "reversed"


async def delete_last_voucher(session: AsyncSession, company: CashCompany, entry_id: UUID) -> dict[str, Any]:
  async with as_user(session, company.user_id, company.company_id):
    return await engine.delete_last_voucher(session, company.company_id, str(entry_id))


async def balance_1510(session: AsyncSession, company: CashCompany) -> Any:
  return await scalar(
    session,
    """
    SELECT COALESCE(SUM(l.debit_amount - l.credit_amount), 0)
      FROM journal_entry_lines l JOIN journal_entries e ON e.id = l.journal_entry_id
     WHERE e.company_id = :c AND e.status IN ('posted', 'reversed') AND l.account_number = '1510'
    """,
    c=company.company_id,
  )


async def force_unlink(session: AsyncSession, invoice_id: UUID) -> None:
  """Move a link with every trigger off: the damage the guards now prevent."""
  await session.execute(text("SET LOCAL session_replication_role = replica"))
  await session.execute(text("UPDATE invoices SET journal_entry_id = NULL WHERE id = :i"), {"i": invoice_id})
  await session.execute(text("SET LOCAL session_replication_role = origin"))


class TestCarryLinkIntegrity:
  """20261018131120"""

  async def test_restores_the_link_when_delete_last_voucher_deletes_the_storno_and_refuses_a_second_carry(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    supplier_invoice_id = await insert_supplier_invoice(session, company)
    carry = await carry_customer_invoice(session, company, invoice_id)
    storno = await storno_entry(session, company, carry)
    assert await invoice_link(session, invoice_id) is None

    assert (await delete_last_voucher(session, company, storno))["deleted"] is True

    assert await entry_status(session, carry) == "posted"
    assert await invoice_link(session, invoice_id) == carry
    assert await live_carry(session, invoice_id, None) == [carry]

    second = await post_carry(session, company)
    result = await record_link(session, company, journal_entry_id=second, invoice_id=invoice_id)
    assert (result["ok"], result["code"]) == (False, "CUTOFF_INVOICE_ALREADY_LINKED")
    assert await marker_kinds(session, company.company_id) == ["receivable_invoice"]

    # The supplier side restores the same way.
    supplier_carry = await carry_supplier_invoice(session, company, supplier_invoice_id)
    supplier_storno = await storno_entry(session, company, supplier_carry)
    assert await supplier_invoice_link(session, supplier_invoice_id) is None
    assert (await delete_last_voucher(session, company, supplier_storno))["deleted"] is True
    assert await supplier_invoice_link(session, supplier_invoice_id) == supplier_carry

  async def test_refuses_to_restore_a_carry_whose_invoice_was_paid_while_the_carry_stood_stornoed(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    carry = await carry_customer_invoice(session, company, invoice_id)
    storno = await storno_entry(session, company, carry)
    # Unlinked, the payment is a plain kontantmetod cash payment: restoring the carry would declare its moms again.
    await insert_invoice_payment_row(session, company, invoice_id, date(2027, 2, 1))

    with pytest.raises(RpcError, match="KONTANTMETOD_CARRY_RESTORE_REFUSED"):
      await delete_last_voucher(session, company, storno)
    assert await entry_status(session, carry) == "reversed"
    assert await entry_status(session, storno) == "posted"
    assert await invoice_link(session, invoice_id) is None

  async def test_refuses_a_second_posted_carry_marker_for_an_invoice_whose_link_was_lost(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    carry = await carry_customer_invoice(session, company, invoice_id)
    await force_unlink(session, invoice_id)
    assert await live_carry(session, invoice_id, None) == []

    second = await post_carry(session, company)
    async with refused(session, "KONTANTMETOD_CARRY_ALREADY_LIVE"):
      await record_link(session, company, journal_entry_id=second, invoice_id=invoice_id)
    async with as_user(session, company.user_id, company.company_id):
      async with refused(session, "KONTANTMETOD_CARRY_ALREADY_LIVE"):
        await record_link(session, company, journal_entry_id=second, invoice_id=invoice_id)
    assert await marker_kinds(session, company.company_id) == ["receivable_invoice"]
    assert await invoice_link(session, invoice_id) is None
    assert await entry_status(session, carry) == "posted"

  async def test_refuses_a_hand_edit_of_a_posted_carrys_link_with_and_without_a_user(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    supplier_invoice_id = await insert_supplier_invoice(session, company)
    carry = await carry_customer_invoice(session, company, invoice_id)
    supplier_carry = await carry_supplier_invoice(session, company, supplier_invoice_id)

    async with as_user(session, company.user_id, company.company_id):
      async with refused(session, "KONTANTMETOD_CARRY_LINK_LOCKED"):
        await session.execute(text("UPDATE invoices SET journal_entry_id = NULL WHERE id = :i"), {"i": invoice_id})
      async with refused(session, "KONTANTMETOD_CARRY_LINK_LOCKED"):
        await session.execute(text("UPDATE supplier_invoices SET registration_journal_entry_id = NULL WHERE id = :i"), {"i": supplier_invoice_id})
    other = await post_carry(session, company)
    async with refused(session, "KONTANTMETOD_CARRY_LINK_LOCKED"):
      await session.execute(text("UPDATE invoices SET journal_entry_id = :e WHERE id = :i"), {"e": other, "i": invoice_id})

    assert await invoice_link(session, invoice_id) == carry
    assert await supplier_invoice_link(session, supplier_invoice_id) == supplier_carry

  async def test_refuses_delete_last_voucher_of_a_carry_settled_or_not_and_leaves_1510_and_the_link_alone(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    carry = await carry_customer_invoice(session, company, invoice_id)
    with pytest.raises(RpcError, match="KONTANTMETOD_CARRY_DELETE_REFUSED"):
      await delete_last_voucher(session, company, carry)

    # Cleared in 2027, as every payment door books it.
    await post_entry(
      session,
      company,
      date(2027, 2, 1),
      "Betalning kundfaktura",
      "invoice_paid",
      invoice_id,
      (Line("1930", debit_amount=1250), Line("1510", credit_amount=1250)),
    )
    await insert_invoice_payment_row(session, company, invoice_id, date(2027, 2, 1))
    assert await balance_1510(session, company) == 0

    with pytest.raises(RpcError, match="KONTANTMETOD_CARRY_DELETE_REFUSED"):
      await delete_last_voucher(session, company, carry)
    assert await entry_status(session, carry) == "posted"
    assert await invoice_link(session, invoice_id) == carry
    assert await balance_1510(session, company) == 0

  async def test_lets_the_sandbox_teardown_window_delete_a_carry_and_nothing_else(self, session: AsyncSession) -> None:
    delete = text("DELETE FROM journal_entries WHERE id = :e")

    async def live(*, sandbox: bool) -> UUID:
      company = await seed_cash_company(session, "cash", sandbox=sandbox)
      return await carry_customer_invoice(session, company, await insert_customer_invoice(session, company))

    # The flag alone opens nothing for a real company.
    real, sandboxed = await live(sandbox=False), await live(sandbox=True)
    async with refused(session, "KONTANTMETOD_CARRY_DELETE_REFUSED"):
      async with sanctioned(session, "gnubok.sandbox_cleanup", "gnubok.allow_delete"):
        await session.execute(delete, {"e": real})
    async with sanctioned(session, "gnubok.sandbox_cleanup", "gnubok.allow_delete"):
      await session.execute(delete, {"e": sandboxed})
    assert await scalar(session, "SELECT count(*) FROM journal_entries WHERE id = :e", e=sandboxed) == 0

  async def test_stornoes_a_carry_whose_invoice_was_part_paid_in_the_closed_year(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    supplier_invoice_id = await insert_supplier_invoice(session, company)
    # Paid in part before period end, then the residual carried.
    await insert_invoice_payment_row(session, company, invoice_id, date(2026, 12, 1), 250)
    await insert_supplier_payment_row(session, company, supplier_invoice_id, PERIOD_END, 100)
    carry = await carry_customer_invoice(
      session, company, invoice_id, (Line("1510", debit_amount=1000), Line("3001", credit_amount=800), Line("2611", credit_amount=200))
    )
    supplier_carry = await carry_supplier_invoice(
      session, company, supplier_invoice_id, (Line("6110", debit_amount=320), Line("2641", debit_amount=80), Line("2440", credit_amount=400))
    )

    await storno_entry(session, company, carry)
    await storno_entry(session, company, supplier_carry)
    assert await entry_status(session, carry) == "reversed"
    assert await entry_status(session, supplier_carry) == "reversed"
    assert await invoice_link(session, invoice_id) is None
    assert await supplier_invoice_link(session, supplier_invoice_id) is None
