"""Port of tests/pg/unlink-supplier-invoice-voucher.pg.test.ts (migration
20261112100000_unlink_supplier_invoice_from_voucher), against
api.supplier_invoices.voucher_settlement_rpc.unlink_supplier_invoice_from_voucher.

link_supplier_invoice_to_voucher marks a supplier invoice paid by pointing a payment row at a verifikat already in the
books; the unlink takes such a link back. Link then unlink leaves the invoice exactly as it was and the journal byte for
byte untouched; with two links the other stands; every row that is not a plain link is refused with nothing written; and
what hangs on the row follows (a bank payment order it settled, the invoice tag on the verifikat's bank row).

Accounted's withUserContext is as_user. 'is granted to authenticated and service_role, not to anon' becomes "no SQL
function of that name is left" (no roles or grants under PLAN 4.1 step 4). The document case is not in the TS.
"""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.supplier_invoices.service import link_supplier_invoice_to_voucher, unlink_supplier_invoice_from_voucher
from api.tests.fixtures.payment_orders import create_order, move_order, read_order
from api.tests.fixtures.payment_orders import seed_supplier_invoice as seed_payable_invoice
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_cash_account, insert_document, insert_transaction, insert_user, scalar
from api.tests.purchasing.settlement_seed import (
  accrual_payment_lines,
  cash_payment_lines,
  seed_company_with_method,
  seed_posted_cutoff,
  seed_supplier_invoice,
  seed_voucher,
)
from api.tests.purchasing.test_pg_link_supplier_invoice_voucher_kontantmetod import equals, invoice_state, journal_fingerprint, matches
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

NOT_FOUND = {"ok": False, "code": "UNLINK_SI_VOUCHER_NOT_FOUND"}
ATTESTED = datetime(2026, 4, 2, 10, tzinfo=UTC)


async def invoice(session: AsyncSession, company: Seeded, total: int = 1250, **columns: Any) -> UUID:
  """Due far in the future unless a test wants it past due."""
  return await seed_supplier_invoice(session, company, total=total, **{"due_date": date(2099, 1, 1), **columns})


async def voucher(session: AsyncSession, company: Seeded, lines: list[Line], **columns: Any) -> UUID:
  return await seed_voucher(session, company, lines, **{"entry_date": date(2026, 4, 28), "source_type": "manual", **columns})


async def link(session: AsyncSession, company: Seeded, invoice_id: UUID, voucher_id: UUID) -> dict[str, Any]:
  return await link_supplier_invoice_to_voucher(session, invoice_id, voucher_id, company.user_id, company.company_id)


async def linked_pair(session: AsyncSession, company: Seeded, invoice_id: UUID, amount: int = 1250, **columns: Any) -> dict[str, Any]:
  """The invoice linked to a payment verifikat of `amount`."""
  result = await link(session, company, invoice_id, await voucher(session, company, accrual_payment_lines(amount), **columns))
  assert result["ok"] is True
  return result


async def unlink(session: AsyncSession, company: Seeded, invoice_id: UUID, payment_id: UUID | str) -> dict[str, Any]:
  return await unlink_supplier_invoice_from_voucher(session, company.company_id, company.user_id, invoice_id, payment_id)


async def payment_row_ids(session: AsyncSession, invoice_id: UUID) -> list[str]:
  rows = await session.execute(text("SELECT id::text FROM supplier_invoice_payments WHERE supplier_invoice_id = :id"), {"id": invoice_id})
  return list(rows.scalars())


async def insert_payment_row(
  session: AsyncSession, company: Seeded, invoice_id: UUID, *, journal_entry_id: UUID | None, transaction_id: UUID | None = None, notes: str | None = None
) -> UUID:
  """A payment row of 1 250 kr written past the link, the way another door would write it."""
  payment_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO supplier_invoice_payments
        (id, user_id, company_id, supplier_invoice_id, payment_date, amount, currency, journal_entry_id, transaction_id, notes)
      VALUES (:id, :u, :c, :si, '2026-04-28', 1250, 'SEK', :je, :tx, :notes)
    """),
    {"id": payment_id, "u": company.user_id, "c": company.company_id, "si": invoice_id, "je": journal_entry_id, "tx": transaction_id, "notes": notes},
  )
  await session.execute(
    text("UPDATE supplier_invoices SET status = 'paid', paid_amount = total, remaining_amount = 0, paid_at = now() WHERE id = :id"), {"id": invoice_id}
  )
  return payment_id


async def refuses(session: AsyncSession, company: Seeded, invoice_id: UUID, payment_id: UUID | str) -> dict[str, Any]:
  """The unlink's refusal, which wrote nothing: the row stands, and the invoice and the journal are as they were."""
  before = await invoice_state(session, invoice_id)
  journal_before = await journal_fingerprint(session, company.company_id)
  result = await unlink(session, company, invoice_id, payment_id)
  assert result["ok"] is False
  assert str(payment_id) in await payment_row_ids(session, invoice_id)
  assert await invoice_state(session, invoice_id) == before
  assert await journal_fingerprint(session, company.company_id) == journal_before
  return result


class TestTakingALinkBack:
  async def test_restores_a_registered_invoice_exactly_and_leaves_the_journal_untouched(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "accrual")
    invoice_id = await invoice(session, company)
    voucher_id = await voucher(session, company, accrual_payment_lines(1250), description="Leverantörsbetalning")
    before = await invoice_state(session, invoice_id)
    journal_before = await journal_fingerprint(session, company.company_id)

    linked = await link(session, company, invoice_id, voucher_id)
    matches(linked, {"ok": True, "invoice_status": "paid"})
    matches(await invoice_state(session, invoice_id), {"status": "paid", "paid_amount": 1250, "remaining_amount": 0})

    equals(
      await unlink(session, company, invoice_id, linked["payment_id"]),
      {
        "ok": True,
        "payment_id": linked["payment_id"],
        "journal_entry_id": str(voucher_id),
        "unlinked_amount": 1250,
        "invoice_status": "registered",
        "paid_amount": 0,
        "remaining_amount": 1250,
        "cleared_transaction_tags": 0,
        "document_on_voucher": False,
      },
    )
    assert await invoice_state(session, invoice_id) == before
    assert await payment_row_ids(session, invoice_id) == []
    assert await journal_fingerprint(session, company.company_id) == journal_before

    # The removed row is kept whole in the audit log.
    audit = await session.execute(
      text("""
        SELECT action, (old_state ->> 'amount')::numeric AS amount, old_state ->> 'journal_entry_id' AS journal_entry_id, actor_id, actor_type, description
          FROM audit_log WHERE company_id = :c AND table_name = 'supplier_invoice_payments' AND record_id = :p
      """),
      {"c": company.company_id, "p": UUID(linked["payment_id"])},
    )
    [row] = audit.mappings().all()
    number = await scalar(session, "SELECT voucher_series || voucher_number FROM journal_entries WHERE id = :id", id=voucher_id)
    assert dict(row) == {
      "action": "DELETE",
      "amount": Decimal(1250),
      "journal_entry_id": str(voucher_id),
      "actor_id": company.user_id,
      "actor_type": "user",
      "description": f"Unlinked verifikat {number} from supplier invoice (unlink_supplier_invoice_from_voucher)",
    }

  async def test_the_verifikat_is_free_again_the_right_invoice_can_be_linked_to_it_afterwards(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "accrual")
    wrong, right = await invoice(session, company), await invoice(session, company)
    voucher_id = await voucher(session, company, accrual_payment_lines(1250))

    linked = await link(session, company, wrong, voucher_id)
    matches(await link(session, company, right, voucher_id), {"ok": False, "code": "LINK_SI_VOUCHER_FULLY_ALLOCATED"})
    matches(await unlink(session, company, wrong, linked["payment_id"]), {"ok": True})
    matches(await link(session, company, right, voucher_id), {"ok": True, "invoice_status": "paid"})

  async def test_an_attested_invoice_goes_back_to_approved_one_past_due_to_overdue(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "accrual")
    attested = await invoice(session, company, 500, status="approved", approved_at=ATTESTED)
    past_due = await invoice(session, company, 700, status="approved", approved_at=ATTESTED, due_date=date(2026, 5, 1))
    a = await linked_pair(session, company, attested, 500)
    b = await linked_pair(session, company, past_due, 700)

    matches(await unlink(session, company, attested, a["payment_id"]), {"ok": True, "invoice_status": "approved"})
    matches(await unlink(session, company, past_due, b["payment_id"]), {"ok": True, "invoice_status": "overdue"})
    equals(await invoice_state(session, past_due), {"status": "overdue", "paid_amount": 0, "remaining_amount": 700, "paid_at": None})

  async def test_with_two_links_taking_one_back_leaves_the_other_standing(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "accrual")
    invoice_id = await invoice(session, company, 1000)
    a = await linked_pair(session, company, invoice_id, 400, entry_date=date(2026, 4, 20))
    assert a["invoice_status"] == "partially_paid"
    b = await linked_pair(session, company, invoice_id, 600)
    assert b["invoice_status"] == "paid"

    matches(
      await unlink(session, company, invoice_id, a["payment_id"]),
      {"ok": True, "unlinked_amount": 400, "invoice_status": "partially_paid", "paid_amount": 600, "remaining_amount": 400},
    )
    equals(await invoice_state(session, invoice_id), {"status": "partially_paid", "paid_amount": 600, "remaining_amount": 400, "paid_at": None})
    assert await payment_row_ids(session, invoice_id) == [b["payment_id"]]

  async def test_works_on_the_19xx_side_of_a_kontantmetod_company(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await invoice(session, company)
    voucher_id = await voucher(session, company, cash_payment_lines(1250, cost_account="4010"))
    journal_before = await journal_fingerprint(session, company.company_id)

    linked = await link(session, company, invoice_id, voucher_id)
    matches(linked, {"ok": True, "invoice_status": "paid"})
    matches(
      await unlink(session, company, invoice_id, linked["payment_id"]),
      {"ok": True, "invoice_status": "registered", "paid_amount": 0, "remaining_amount": 1250},
    )
    assert await journal_fingerprint(session, company.company_id) == journal_before


class TestWhatIsNotAPlainLinkIsRefused:
  async def test_an_unknown_payment_row_or_one_of_another_invoice(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "accrual")
    invoice_id, other = await invoice(session, company), await invoice(session, company)
    linked = await linked_pair(session, company, invoice_id)
    before = await invoice_state(session, invoice_id)

    assert await unlink(session, company, invoice_id, uuid4()) == NOT_FOUND
    assert await unlink(session, company, other, linked["payment_id"]) == NOT_FOUND
    assert await payment_row_ids(session, invoice_id) == [linked["payment_id"]]
    assert await invoice_state(session, invoice_id) == before

  async def test_a_row_booked_from_a_bank_row(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "accrual")
    invoice_id = await invoice(session, company)
    cash_account_id = await insert_cash_account(session, company.company_id, "1930")
    transaction_id = await insert_transaction(session, company.company_id, company.user_id, amount=-1250, cash_account_id=cash_account_id)
    payment_id = await insert_payment_row(session, company, invoice_id, journal_entry_id=None, transaction_id=transaction_id)
    assert await refuses(session, company, invoice_id, payment_id) == {
      "ok": False,
      "code": "UNLINK_SI_VOUCHER_NOT_A_LINK",
      "details": {"reason": "bank_transaction"},
    }

  async def test_a_row_without_a_verifikat(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "accrual")
    invoice_id = await invoice(session, company)
    payment_id = await insert_payment_row(session, company, invoice_id, journal_entry_id=None)
    assert await refuses(session, company, invoice_id, payment_id) == {
      "ok": False,
      "code": "UNLINK_SI_VOUCHER_NOT_A_LINK",
      "details": {"reason": "no_voucher"},
    }

  async def test_a_row_on_a_payment_verifikat_that_payment_is_undone_by_a_storno(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "accrual")
    invoice_id = await invoice(session, company)
    voucher_id = await voucher(session, company, accrual_payment_lines(1250), source_type="supplier_invoice_paid", source_id=invoice_id)
    payment_id = await insert_payment_row(session, company, invoice_id, journal_entry_id=voucher_id)
    matches(
      await refuses(session, company, invoice_id, payment_id),
      {"code": "UNLINK_SI_VOUCHER_PAYMENT_VOUCHER", "details": {"source_type": "supplier_invoice_paid"}},
    )

  async def test_a_row_on_the_verifikat_the_invoice_names_as_its_own_payment(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "accrual")
    invoice_id = await invoice(session, company)
    voucher_id = await voucher(session, company, accrual_payment_lines(1250))
    payment_id = await insert_payment_row(session, company, invoice_id, journal_entry_id=voucher_id)
    await session.execute(text("UPDATE supplier_invoices SET payment_journal_entry_id = :je WHERE id = :id"), {"je": voucher_id, "id": invoice_id})
    assert (await refuses(session, company, invoice_id, payment_id))["code"] == "UNLINK_SI_VOUCHER_PAYMENT_VOUCHER"

  async def test_the_row_of_a_kvittning(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "accrual")
    invoice_id = await invoice(session, company)
    lines = [Line("2440", debit_amount=1250), Line("1510", credit_amount=1250)]
    voucher_id = await voucher(session, company, lines, source_type="counterparty_setoff", source_id=uuid4())
    payment_id = await insert_payment_row(session, company, invoice_id, journal_entry_id=voucher_id)
    assert await refuses(session, company, invoice_id, payment_id) == {"ok": False, "code": "UNLINK_SI_VOUCHER_SETOFF"}

  async def test_a_settlement_evidence_row_it_never_advanced_the_invoice(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "accrual")
    invoice_id = await invoice(session, company)
    voucher_id = await voucher(session, company, accrual_payment_lines(1250))
    payment_id = await insert_payment_row(session, company, invoice_id, journal_entry_id=voucher_id, notes="settlement-evidence: import")
    assert await refuses(session, company, invoice_id, payment_id) == {"ok": False, "code": "UNLINK_SI_VOUCHER_SETTLEMENT_EVIDENCE"}

  async def test_a_foreign_currency_invoice_the_link_booked_a_kursdifferens_verifikat_with_it(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "accrual")
    # The residual's accounts: the purchasing tests fake the engine's on-demand BAS backfill to nothing (engine_fakes).
    await session.execute(
      text("""
        INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance, is_active)
        VALUES (:u, :c, '2440', 'Leverantörsskulder', 2, 'liability', 'credit', true), (:u, :c, '7960', 'Valutakursförluster', 7, 'expense', 'debit', true)
      """),
      {"u": company.user_id, "c": company.company_id},
    )
    invoice_id = await invoice(session, company, 100, currency="EUR", exchange_rate=11)
    linked = await linked_pair(session, company, invoice_id, 1130)
    assert linked["invoice_status"] == "paid"
    assert linked["fx_journal_entry_id"] is not None
    matches(
      await refuses(session, company, invoice_id, linked["payment_id"]),
      {"code": "UNLINK_SI_VOUCHER_FOREIGN_CURRENCY", "details": {"invoice_currency": "EUR"}},
    )

  async def test_an_invoice_that_has_moved_on_since_the_link(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "accrual")
    invoice_id = await invoice(session, company)
    linked = await linked_pair(session, company, invoice_id)
    await session.execute(text("UPDATE supplier_invoices SET status = 'credited' WHERE id = :id"), {"id": invoice_id})
    assert await refuses(session, company, invoice_id, linked["payment_id"]) == {
      "ok": False,
      "code": "UNLINK_SI_VOUCHER_INVOICE_NOT_SETTLED",
      "details": {"status": "credited"},
    }

  async def test_a_posted_kontantmetod_cut_off_that_counted_the_invoice_as_paid(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await invoice(session, company)
    linked = await link(session, company, invoice_id, await voucher(session, company, cash_payment_lines(1250, cost_account="4010")))
    assert linked["ok"] is True
    # The year is closed afterwards: its cut-off left this invoice out as paid.
    await seed_posted_cutoff(session, company, cost_account="4010", amount=300)
    assert await refuses(session, company, invoice_id, linked["payment_id"]) == {
      "ok": False,
      "code": "UNLINK_SI_VOUCHER_CUTOFF_ALREADY_POSTED",
      "details": {"payment_date": "2026-04-28", "invoice_date": "2026-04-01"},
    }


class TestWhatHangsOnTheRow:
  async def test_the_bank_row_stays_reconciled_to_the_verifikat_and_loses_its_invoice_tag(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "accrual")
    invoice_id = await invoice(session, company, 1500)
    voucher_id = await voucher(session, company, accrual_payment_lines(1500))
    linked = await link(session, company, invoice_id, voucher_id)
    # What the link's wrapper writes when one bank row matches.
    transaction_id = await insert_transaction(session, company.company_id, company.user_id, amount=-1500, journal_entry_id=voucher_id)
    await session.execute(
      text("UPDATE transactions SET supplier_invoice_id = :si, is_business = true WHERE id = :id"), {"si": invoice_id, "id": transaction_id}
    )

    matches(await unlink(session, company, invoice_id, linked["payment_id"]), {"ok": True, "cleared_transaction_tags": 1})
    row = await session.execute(text("SELECT journal_entry_id, supplier_invoice_id, is_business FROM transactions WHERE id = :id"), {"id": transaction_id})
    assert tuple(row.one()) == (voucher_id, None, True)

  async def test_a_bank_payment_order_the_link_settled_is_unsettled_again(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, None)
    world = await seed_payable_invoice(session, "737.5", company)
    order = await create_order(session, world, "737.5")
    await move_order(session, order.id, "executed")

    voucher_id = await voucher(session, company, accrual_payment_lines(Decimal("737.5")), entry_date=date(2026, 10, 20))
    linked = await link(session, company, world.invoice_id, voucher_id)
    matches(linked, {"ok": True, "invoice_status": "paid"})
    matches(await read_order(session, order.id), {"status": "executed", "supplier_invoice_payment_id": UUID(linked["payment_id"])})

    matches(await unlink(session, company, world.invoice_id, linked["payment_id"]), {"ok": True})
    matches(await read_order(session, order.id), {"status": "executed", "supplier_invoice_payment_id": None, "matched_at": None})
    events = "SELECT count(*) FROM payment_order_events WHERE payment_order_id = :id AND event_type = 'unmatched'"
    assert await scalar(session, events, id=order.id) == 1

  async def test_a_document_on_the_verifikat_stays_there_and_the_caller_is_told(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "accrual")
    invoice_id = await invoice(session, company)
    voucher_id = await voucher(session, company, accrual_payment_lines(1250))
    document_id = await insert_document(session, company, voucher_id)
    await session.execute(text("UPDATE supplier_invoices SET document_id = :d WHERE id = :id"), {"d": document_id, "id": invoice_id})
    linked = await link(session, company, invoice_id, voucher_id)

    assert (await unlink(session, company, invoice_id, linked["payment_id"]))["document_on_voucher"] is True
    assert await scalar(session, "SELECT journal_entry_id FROM document_attachments WHERE id = :id", id=document_id) == voucher_id


class TestWhoMayCallIt:
  async def test_answers_not_found_for_another_company_whoever_asks_and_writes_nothing(self, session: AsyncSession) -> None:
    a = await seed_company_with_method(session, "accrual")
    b = await seed_company_with_method(session, "accrual")
    invoice_id = await invoice(session, a)
    linked = await linked_pair(session, a, invoice_id)
    before = await invoice_state(session, invoice_id)

    # A member of company B naming company A: the guard answers before any read.
    async with as_user(session, b.user_id, b.company_id):
      assert await unlink_supplier_invoice_from_voucher(session, a.company_id, b.user_id, invoice_id, linked["payment_id"]) == NOT_FOUND
    # The right ids under the wrong company.
    assert await unlink(session, b, invoice_id, linked["payment_id"]) == NOT_FOUND
    assert await payment_row_ids(session, invoice_id) == [linked["payment_id"]]
    assert await invoice_state(session, invoice_id) == before

  async def test_a_member_unlinks_through_a_user_session_whatever_the_user_id_says(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "accrual")
    invoice_id = await invoice(session, company)
    linked = await linked_pair(session, company, invoice_id)
    someone_else = await insert_user(session)

    async with as_user(session, company.user_id, company.company_id):
      result = await unlink_supplier_invoice_from_voucher(session, company.company_id, someone_else, invoice_id, linked["payment_id"])
    matches(result, {"ok": True, "invoice_status": "registered"})
    # The session's user signs the audit row, not the one named.
    actor = "SELECT actor_id FROM audit_log WHERE table_name = 'supplier_invoice_payments' AND record_id = :p"
    assert await scalar(session, actor, p=UUID(linked["payment_id"])) == company.user_id

  async def test_no_sql_function_is_left_beside_the_service(self, session: AsyncSession) -> None:
    assert await scalar(session, "SELECT count(*) FROM pg_proc WHERE proname = 'unlink_supplier_invoice_from_voucher'") == 0
