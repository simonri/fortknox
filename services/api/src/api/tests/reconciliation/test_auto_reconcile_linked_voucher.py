"""src/lib/reconciliation/__tests__/auto-reconcile-linked-voucher.test.ts against
api.reconciliation.bank_reconciliation.auto_reconcile_transaction_for_linked_voucher, on real rows.

The TS queued each read's answer, a full manualLink success sequence included; here the voucher, its lines, the cash
accounts and the candidate transactions are rows, and manual_link runs for real. A foreign candidate sits on the EUR
account's own cash_accounts row: a non-primary account's read is scoped strictly to its id, so the TS's NULL
cash_account_id would never reach it. The other modules' stubs run their TS bodies (fakes.install_fakes)."""

from datetime import date
from uuid import UUID

import pytest
from api.reconciliation.bank_reconciliation import auto_reconcile_transaction_for_linked_voucher
from api.tests.fixtures.pg import Seeded
from api.tests.reconciliation.fakes import MatchLog, install_fakes
from api.tests.reconciliation.rows import L, cash_account, entry, invoice, supplier_invoice, transaction, tx_row
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ON = date(2026, 5, 10)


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


class TestAutoReconcileTransactionForLinkedVoucher:
  async def test_links_the_single_matching_unbooked_transaction_for_a_customer_payment(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog
  ) -> None:
    await sek_primary(session, tenant)
    je = await entry(session, tenant, 1, (L("1930", debit_amount=1000), L("1510", credit_amount=1000)), on=ON)
    tx = await transaction(session, tenant, 1000, ON)
    inv = await invoice(session, tenant)

    assert await run(session, tenant, je, invoice_id=inv) == {"linkedTransactionId": str(tx)}
    row = await tx_row(session, tx)
    assert (row["journal_entry_id"], row["reconciliation_method"]) == (str(je), "manual")
    invoice_id = (await session.execute(text("SELECT invoice_id FROM transactions WHERE id = :t"), {"t": tx})).scalar()
    assert str(invoice_id) == str(inv)
    assert [c[2] for c in match_log.calls] == ["linked_to_existing_voucher"]

  async def test_links_the_single_matching_unbooked_transaction_for_a_supplier_payment(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog
  ) -> None:
    await sek_primary(session, tenant)
    je = await entry(session, tenant, 1, (L("2440", debit_amount=1000), L("1930", credit_amount=1000)), on=ON)
    tx = await transaction(session, tenant, -1000, ON)
    si = await supplier_invoice(session, tenant)

    assert await run(session, tenant, je, supplier_invoice_id=si) == {"linkedTransactionId": str(tx)}

  async def test_does_nothing_when_a_transaction_is_already_reconciled_to_the_voucher(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    await sek_primary(session, tenant)
    je = await entry(session, tenant, 1, (L("1930", debit_amount=1000), L("1510", credit_amount=1000)), on=ON)
    await transaction(session, tenant, 1000, ON, journal_entry_id=je)
    free = await transaction(session, tenant, 1000, ON)

    assert await run(session, tenant, je) is None
    assert (await tx_row(session, free))["journal_entry_id"] is None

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
