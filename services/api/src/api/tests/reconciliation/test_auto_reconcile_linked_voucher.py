"""src/lib/reconciliation/__tests__/auto-reconcile-linked-voucher.test.ts against
api.reconciliation.bank_reconciliation.auto_reconcile_transaction_for_linked_voucher, on real rows.

The TS queued each read's answer, a full manualLink success sequence included; here the voucher, its lines, the cash
accounts and the candidate transactions are rows, and manual_link runs for real. A foreign candidate sits on the EUR
account's own cash_accounts row: a non-primary account's read is scoped strictly to its id, so the TS's NULL
cash_account_id would never reach it. The other modules' stubs run their TS bodies (fakes.install_fakes).

At f55bc8614 a row holding the voucher through a bank_line slice counts as its holder, and the one row that already
holds it gets the invoice tag."""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.reconciliation import db
from api.reconciliation.bank_reconciliation import auto_reconcile_transaction_for_linked_voucher
from api.tests.fixtures.pg import Seeded
from api.tests.reconciliation.conftest import Recorder
from api.tests.reconciliation.fakes import MatchLog, install_fakes
from api.tests.reconciliation.rows import L, cash_account, entry, invoice, junction, supplier_invoice, transaction, tx_row
from api.transactions import inbox_underlag
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ON = date(2026, 5, 10)

INCOME = (L("1930", debit_amount=1000), L("1510", credit_amount=1000))
EXPENSE = (L("2440", debit_amount=1000), L("1930", credit_amount=1000))


@pytest.fixture
def match_log(monkeypatch: pytest.MonkeyPatch) -> MatchLog:
  return install_fakes(monkeypatch)


async def sek_primary(session: AsyncSession, s: Seeded) -> UUID:
  return await cash_account(session, s.company_id, "1930", is_primary=True)


async def eur_1932(session: AsyncSession, s: Seeded) -> UUID:
  return await cash_account(session, s.company_id, "1932", currency="EUR")


async def run(session: AsyncSession, s: Seeded, je: UUID, *, invoice_id: UUID | None = None, supplier_invoice_id: UUID | None = None) -> dict[str, str] | None:
  return await auto_reconcile_transaction_for_linked_voucher(
    session,
    s.company_id,
    s.user_id,
    str(je),
    invoice_id=None if invoice_id is None else str(invoice_id),
    supplier_invoice_id=None if supplier_invoice_id is None else str(supplier_invoice_id),
  )


async def tags(session: AsyncSession, tx: UUID) -> dict[str, Any]:
  """What the link path writes on a row: its pointer, its invoice tags and the match hints."""
  row = await db.one(
    session,
    """
    SELECT journal_entry_id, invoice_id, supplier_invoice_id, potential_invoice_id, potential_supplier_invoice_id,
           potential_rot_rut_payout_request_id
      FROM transactions WHERE id = CAST(:t AS uuid)
    """,
    {"t": str(tx)},
  )
  assert row is not None
  return row


async def seed_hints(session: AsyncSession, s: Seeded, tx: UUID) -> dict[str, str]:
  """Point every invoice match hint of a row at a real document. Returns what was written."""
  request_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO rot_rut_payout_requests (id, company_id, user_id, deduction_type, name, status, requested_total, file_name)
      VALUES (:id, :c, :u, 'rot', 'ROT 2026-05', 'submitted', 1000, 'rot.xml')
    """),
    {"id": request_id, "c": s.company_id, "u": s.user_id},
  )
  hints = {
    "potential_invoice_id": await invoice(session, s),
    "potential_supplier_invoice_id": await supplier_invoice(session, s, arrival=2),
    "potential_rot_rut_payout_request_id": request_id,
  }
  await session.execute(
    text("""
      UPDATE transactions
         SET potential_invoice_id = :potential_invoice_id, potential_supplier_invoice_id = :potential_supplier_invoice_id,
             potential_rot_rut_payout_request_id = :potential_rot_rut_payout_request_id
       WHERE id = :t
    """),
    {**hints, "t": tx},
  )
  return {k: str(v) for k, v in hints.items()}


def tagged(je: UUID, hints: dict[str, str], *, inv: UUID | None = None, si: UUID | None = None) -> dict[str, Any]:
  """The row after the TS's tag payload: a customer tag leaves the supplier hint, which is not in its payload."""
  return {
    "journal_entry_id": str(je),
    "invoice_id": None if inv is None else str(inv),
    "supplier_invoice_id": None if si is None else str(si),
    "potential_invoice_id": None,
    "potential_supplier_invoice_id": hints["potential_supplier_invoice_id"] if si is None else None,
    "potential_rot_rut_payout_request_id": None,
  }


class TestAutoReconcileTransactionForLinkedVoucher:
  async def test_links_the_single_matching_unbooked_transaction_for_a_customer_payment(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog
  ) -> None:
    await sek_primary(session, tenant)
    je = await entry(session, tenant, 1, (L("1930", debit_amount=1000), L("1510", credit_amount=1000)), on=ON)
    tx = await transaction(session, tenant, 1000, ON)
    inv = await invoice(session, tenant)
    hints = await seed_hints(session, tenant, tx)

    assert await run(session, tenant, je, invoice_id=inv) == {"linkedTransactionId": str(tx)}
    row = await tx_row(session, tx)
    assert (row["journal_entry_id"], row["reconciliation_method"]) == (str(je), "manual")
    assert await tags(session, tx) == tagged(je, hints, inv=inv)
    assert [c[2] for c in match_log.calls] == ["linked_to_existing_voucher"]

  async def test_skips_a_row_booked_through_a_bank_line_link(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    # It has no pointer, and one written here would anchor it to a second verifikat.
    cash = await sek_primary(session, tenant)
    other = await entry(session, tenant, 1, INCOME, on=ON)
    je = await entry(session, tenant, 2, INCOME, on=ON)
    tx = await transaction(session, tenant, 1000, ON, cash_account_id=cash)
    await junction(session, tenant, tx, other, 1000)
    inv = await invoice(session, tenant)

    assert await run(session, tenant, je, invoice_id=inv) is None
    row = await tags(session, tx)
    assert (row["journal_entry_id"], row["invoice_id"]) == (None, None)

  async def test_still_links_a_row_whose_only_link_is_a_supplementary_one(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    # A residual is not the booking of the bank line.
    cash = await sek_primary(session, tenant)
    residual = await entry(session, tenant, 1, (L("6570", debit_amount=5), L("2990", credit_amount=5)), on=ON)
    je = await entry(session, tenant, 2, INCOME, on=ON)
    tx = await transaction(session, tenant, 1000, ON, cash_account_id=cash)
    await junction(session, tenant, tx, residual, 5, role="other")
    inv = await invoice(session, tenant)

    assert await run(session, tenant, je, invoice_id=inv) == {"linkedTransactionId": str(tx)}

  async def test_leaves_the_rows_underlag_on_the_row(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, monkeypatch: pytest.MonkeyPatch) -> None:
    # crm#1101: an anchored document stays the verifikat's underlag, and Koppla bort only clears the row's pointer, so
    # a wrong guess could not free it.
    propagate = Recorder()
    monkeypatch.setattr(inbox_underlag, "propagate_underlag_for_booked_transaction", propagate)
    await sek_primary(session, tenant)
    je = await entry(session, tenant, 1, EXPENSE, on=ON)
    tx = await transaction(session, tenant, -1000, ON)
    si = await supplier_invoice(session, tenant)

    assert await run(session, tenant, je, supplier_invoice_id=si) == {"linkedTransactionId": str(tx)}
    assert propagate.calls == []

  async def test_links_the_single_matching_unbooked_transaction_for_a_supplier_payment(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog
  ) -> None:
    await sek_primary(session, tenant)
    je = await entry(session, tenant, 1, (L("2440", debit_amount=1000), L("1930", credit_amount=1000)), on=ON)
    tx = await transaction(session, tenant, -1000, ON)
    si = await supplier_invoice(session, tenant)
    hints = await seed_hints(session, tenant, tx)

    assert await run(session, tenant, je, supplier_invoice_id=si) == {"linkedTransactionId": str(tx)}
    assert await tags(session, tx) == tagged(je, hints, si=si)

  async def test_keeps_the_link_when_the_invoice_tag_is_refused(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    # The row's payment row names another supplier invoice and has no verifikat, so the row is open but the tag is refused.
    await sek_primary(session, tenant)
    je = await entry(session, tenant, 1, EXPENSE, on=ON)
    tx = await transaction(session, tenant, -1000, ON)
    si = await supplier_invoice(session, tenant)
    other = await supplier_invoice(session, tenant, arrival=2)
    await session.execute(
      text("""
        INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount, currency, transaction_id)
        VALUES (:u, :c, :i, :d, 1000, 'SEK', :t)
      """),
      {"u": tenant.user_id, "c": tenant.company_id, "i": other, "d": ON, "t": tx},
    )

    assert await run(session, tenant, je, supplier_invoice_id=si) == {"linkedTransactionId": str(tx)}
    row = await tags(session, tx)
    assert (row["journal_entry_id"], row["supplier_invoice_id"]) == (str(je), None)
    assert [c[2] for c in match_log.calls] == ["linked_to_existing_voucher"]

  # A row already holds the voucher (a sweep, a typed verifikat linked at posting): never a second link, but the holder
  # gets the invoice tag the link writes, when that is unambiguous (#204).

  @pytest.mark.parametrize("kind", ["customer", "supplier"])
  async def test_tags_the_untagged_row_that_already_holds_the_voucher_without_linking_anything(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, kind: str
  ) -> None:
    cash = await sek_primary(session, tenant)
    amount = 1000 if kind == "customer" else -1000
    je = await entry(session, tenant, 1, INCOME if kind == "customer" else EXPENSE, on=ON)
    held = await transaction(session, tenant, amount, ON, journal_entry_id=je, cash_account_id=cash)
    free = await transaction(session, tenant, amount, ON, cash_account_id=cash)
    inv = await invoice(session, tenant) if kind == "customer" else None
    si = await supplier_invoice(session, tenant) if kind == "supplier" else None
    hints = await seed_hints(session, tenant, held)

    # Nothing was linked by this call: the caller does not report a reconciled row.
    assert await run(session, tenant, je, invoice_id=inv, supplier_invoice_id=si) is None
    assert await tags(session, held) == tagged(je, hints, inv=inv, si=si)
    row = await tags(session, free)
    assert (row["journal_entry_id"], row["invoice_id"], row["supplier_invoice_id"]) == (None, None, None)
    assert [c[1:3] for c in match_log.calls] == [(str(held), "linked_to_existing_voucher")]

  @pytest.mark.parametrize("kind", ["customer", "supplier"])
  async def test_leaves_a_row_that_already_carries_an_invoice_tag_untouched(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, kind: str
  ) -> None:
    cash = await sek_primary(session, tenant)
    je = await entry(session, tenant, 1, INCOME, on=ON)
    held = await transaction(session, tenant, 1000, ON, journal_entry_id=je, cash_account_id=cash)
    if kind == "customer":
      await session.execute(text("UPDATE transactions SET invoice_id = :i WHERE id = :t"), {"i": await invoice(session, tenant), "t": held})
    else:
      await session.execute(text("UPDATE transactions SET supplier_invoice_id = :i WHERE id = :t"), {"i": await supplier_invoice(session, tenant), "t": held})
    before = await tags(session, held)
    inv = await invoice(session, tenant)

    assert await run(session, tenant, je, invoice_id=inv) is None
    assert await tags(session, held) == before
    assert match_log.calls == []

  @pytest.mark.parametrize("kind", ["pointer", "slice"])
  async def test_leaves_a_row_that_holds_another_verifikat_untouched(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, monkeypatch: pytest.MonkeyPatch, kind: str
  ) -> None:
    cash = await sek_primary(session, tenant)
    je = await entry(session, tenant, 1, INCOME, on=ON)
    other = await entry(session, tenant, 2, INCOME, on=ON)
    held = await transaction(session, tenant, 1000, ON, journal_entry_id=je, cash_account_id=cash)
    if kind == "slice":
      await junction(session, tenant, held, other, 1000)
    else:
      # Another writer moves the pointer after the holders are read: before the cash accounts read, which follows it.
      read = db.rows

      async def rows(session: AsyncSession, sql: str, params: Any = None) -> list[dict[str, Any]]:
        if "FROM cash_accounts" in sql:
          await session.execute(text("UPDATE transactions SET journal_entry_id = :je WHERE id = :t"), {"je": other, "t": held})
        return await read(session, sql, params)

      monkeypatch.setattr(db, "rows", rows)
    inv = await invoice(session, tenant)

    assert await run(session, tenant, je, invoice_id=inv) is None
    assert (await tags(session, held))["invoice_id"] is None
    assert match_log.calls == []

  async def test_tags_nothing_when_several_rows_hold_the_voucher(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    # N:1: which one paid is not known.
    cash = await sek_primary(session, tenant)
    je = await entry(session, tenant, 1, INCOME, on=ON)
    held = [await transaction(session, tenant, 500, ON, journal_entry_id=je, cash_account_id=cash) for _ in range(2)]
    free = await transaction(session, tenant, 1000, ON, cash_account_id=cash)
    inv = await invoice(session, tenant)

    assert await run(session, tenant, je, invoice_id=inv) is None
    assert [(await tags(session, tx))["invoice_id"] for tx in held] == [None, None]
    assert (await tags(session, free))["journal_entry_id"] is None
    assert match_log.calls == []

  async def test_does_not_link_a_second_row_when_a_bulk_booked_row_holds_the_voucher_through_a_slice(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog
  ) -> None:
    # GitHub #3507: the pointer stays NULL for a samlingsverifikat's rows, so the pointer-only check read the voucher as
    # free and attached a second row. A row holding it only through a slice has no pointer to tag beside.
    cash = await sek_primary(session, tenant)
    je = await entry(session, tenant, 1, INCOME, on=ON)
    # Outside the candidate window, so the free row is the search's only match.
    bulk = await transaction(session, tenant, 1000, date(2026, 4, 20), cash_account_id=cash)
    await junction(session, tenant, bulk, je, 1000)
    free = await transaction(session, tenant, 1000, ON, cash_account_id=cash)
    inv = await invoice(session, tenant)

    assert await run(session, tenant, je, invoice_id=inv) is None
    for tx in (bulk, free):
      row = await tags(session, tx)
      assert (row["journal_entry_id"], row["invoice_id"]) == (None, None)
    assert match_log.calls == []

  async def test_does_nothing_when_the_voucher_has_no_cash_account_line(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    # An AR/AP reclass.
    await sek_primary(session, tenant)
    je = await entry(session, tenant, 1, (L("1510", debit_amount=1000), L("3001", credit_amount=1000)), on=ON)
    await transaction(session, tenant, 1000, ON)

    assert await run(session, tenant, je) is None

  async def test_does_nothing_when_the_voucher_touches_two_cash_accounts(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    # A transfer.
    await sek_primary(session, tenant)
    await eur_1932(session, tenant)
    je = await entry(session, tenant, 1, (L("1930", credit_amount=1000), L("1932", debit_amount=1000)), on=ON)
    await transaction(session, tenant, -1000, ON)

    assert await run(session, tenant, je) is None

  async def test_does_nothing_when_two_unbooked_transactions_match_the_amount(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    await sek_primary(session, tenant)
    je = await entry(session, tenant, 1, (L("1930", debit_amount=1000), L("1510", credit_amount=1000)), on=ON)
    await transaction(session, tenant, 1000, ON)
    await transaction(session, tenant, 1000, ON)

    assert await run(session, tenant, je) is None

  async def test_does_nothing_when_no_candidate_matches_the_bank_movement_amount(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    await sek_primary(session, tenant)
    je = await entry(session, tenant, 1, (L("1930", debit_amount=1000), L("1510", credit_amount=1000)), on=ON)
    await transaction(session, tenant, 5000, ON)

    assert await run(session, tenant, je) is None

  # Foreign-currency accounts: this path PERSISTS a link, so a wrong-unit comparison writes the wrong conclusion.

  async def test_does_not_link_a_same_magnitude_sek_figure_transaction_on_a_eur_account(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog
  ) -> None:
    await sek_primary(session, tenant)
    eur = await eur_1932(session, tenant)
    # 100 EUR at 11.50 = 1150 SEK in the ledger columns.
    je = await entry(session, tenant, 1, (L("1932", debit_amount=1150, currency="EUR", amount_in_currency=100), L("1510", credit_amount=1150)), on=ON)
    # A 1150 EUR row on the account: the same number as the SEK figure, a different amount of money.
    lookalike = await transaction(session, tenant, 1150, ON, currency="EUR", cash_account_id=eur)

    assert await run(session, tenant, je) is None
    assert (await tx_row(session, lookalike))["journal_entry_id"] is None

  async def test_links_the_transaction_whose_eur_amount_matches_the_voucher_bank_leg(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    await sek_primary(session, tenant)
    eur = await eur_1932(session, tenant)
    je = await entry(session, tenant, 1, (L("1932", debit_amount=1150, currency="EUR", amount_in_currency=100), L("1510", credit_amount=1150)), on=ON)
    settlement = await transaction(session, tenant, 100, ON, currency="EUR", cash_account_id=eur)
    inv = await invoice(session, tenant)

    assert await run(session, tenant, je, invoice_id=inv) == {"linkedTransactionId": str(settlement)}

  async def test_does_nothing_when_a_eur_account_voucher_line_carries_no_eur_amount(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    # No per-row rate on the bank leg (SIE import, pre-FX booking): nothing safe to compare.
    await sek_primary(session, tenant)
    eur = await eur_1932(session, tenant)
    je = await entry(session, tenant, 1, (L("1932", debit_amount=1150), L("1510", credit_amount=1150)), on=ON)
    await transaction(session, tenant, 1150, ON, currency="EUR", cash_account_id=eur)

    assert await run(session, tenant, je) is None

  async def test_still_links_on_a_sek_account_when_the_voucher_line_carries_a_foreign_label(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog
  ) -> None:
    # A SEK payment of a EUR invoice labels the line 'EUR' while debit/credit are SEK.
    await sek_primary(session, tenant)
    je = await entry(session, tenant, 1, (L("2440", debit_amount=1150), L("1930", credit_amount=1150, currency="EUR", amount_in_currency=100)), on=ON)
    tx = await transaction(session, tenant, -1150, ON)
    si = await supplier_invoice(session, tenant)

    assert await run(session, tenant, je, supplier_invoice_id=si) == {"linkedTransactionId": str(tx)}

  async def test_does_nothing_when_the_voucher_is_not_posted(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    await sek_primary(session, tenant)
    je = await entry(session, tenant, 0, (L("1930", debit_amount=1000), L("1510", credit_amount=1000)), on=ON, status="draft")
    await transaction(session, tenant, 1000, ON)

    assert await run(session, tenant, je) is None
