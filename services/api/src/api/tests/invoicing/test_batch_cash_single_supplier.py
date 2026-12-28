"""settle_single_supplier_payment (src/lib/invoices/batch-cash-single-supplier.ts), the refusals and the momskoder the ported
match-batch-single-supplier.test.ts (tests/banking/test_match_batch_single_supplier.py) does not reach."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import structlog
from api.bookkeeping.fiscal_year_service import OperationContext
from api.invoices.batch_cash_single_supplier import settle_single_supplier_payment
from api.invoices.service import OperationOutcome
from api.models.user import User
from api.tests.banking.conftest import insert_transaction, replica
from api.tests.banking.match_fakes import insert_supplier_invoice, insert_supplier_items
from api.tests.ledger.conftest import insert_account
from sqlalchemy.ext.asyncio import AsyncSession


async def _row(session: AsyncSession, company: UUID, user: User, amount: int, **columns: Any) -> UUID:
  async with replica(session):
    return await insert_transaction(session, company, user.id, amount=Decimal(amount), tx_date=date(2026, 10, 20), **columns)


async def _settle(session: AsyncSession, company: UUID, user: User, tx_id: UUID, invoice_id: UUID, amount: Any = 1000) -> OperationOutcome:
  ctx = OperationContext(session, company, user.id, structlog.get_logger())
  allocation = {"kind": "supplier_invoice", "supplier_invoice_id": str(invoice_id), "amount": amount}
  return await settle_single_supplier_payment(ctx, str(tx_id), allocation, dry_run=True)


@pytest.mark.asyncio
class TestRefusals:
  async def test_a_row_that_does_not_exist(self, session: AsyncSession, company: UUID, user: User) -> None:
    outcome = await _settle(session, company, user, uuid4(), uuid4())
    assert (outcome.ok, outcome.code) == (False, "BATCH_TX_NOT_FOUND")

  @pytest.mark.parametrize(("amount", "code"), [(0, "BATCH_TX_ZERO_AMOUNT"), (1000, "BATCH_DIRECTION_MISMATCH")])
  async def test_a_row_that_is_not_an_outgoing_payment(self, session: AsyncSession, company: UUID, user: User, amount: int, code: str) -> None:
    outcome = await _settle(session, company, user, await _row(session, company, user, amount), uuid4())
    assert (outcome.ok, outcome.code) == (False, code)

  async def test_a_row_that_already_pays_a_supplier_invoice(self, session: AsyncSession, company: UUID, user: User) -> None:
    linked = await insert_supplier_invoice(session, company, user.id)
    tx_id = await _row(session, company, user, -1000, supplier_invoice_id=linked)
    outcome = await _settle(session, company, user, tx_id, uuid4())
    assert (outcome.ok, outcome.code) == (False, "MATCH_SI_TX_ALREADY_LINKED")
    assert outcome.details == {"existingSupplierInvoiceId": str(linked)}

  @pytest.mark.parametrize(
    ("amount", "code"),
    [
      (Decimal("1000.01"), "BATCH_AMOUNT_EXCEEDS_TX"),
      (Decimal("999.99"), "BATCH_AMOUNT_BELOW_TX"),
      (Decimal("1000.004"), "BATCH_SUPPLIER_INVOICE_NOT_FOUND"),
    ],
  )
  async def test_an_allocation_must_be_the_whole_row_within_half_an_ore(
    self, session: AsyncSession, company: UUID, user: User, amount: Decimal, code: str
  ) -> None:
    outcome = await _settle(session, company, user, await _row(session, company, user, -1000), uuid4(), amount)
    assert (outcome.ok, outcome.code) == (False, code)

  async def test_an_invoice_that_does_not_exist_is_named(self, session: AsyncSession, company: UUID, user: User) -> None:
    missing = uuid4()
    outcome = await _settle(session, company, user, await _row(session, company, user, -1000), missing)
    assert (outcome.code, outcome.details) == ("BATCH_SUPPLIER_INVOICE_NOT_FOUND", {"missing": [str(missing)]})


@pytest.mark.asyncio
@pytest.mark.parametrize(("treatment", "has_basis_pair"), [(None, True), ("reverse_charge_eu_services", False)])
async def test_the_dry_run_reads_the_companys_momskoder_for_a_reverse_charge_invoice(
  session: AsyncSession, company: UUID, user: User, treatment: str | None, has_basis_pair: bool
) -> None:
  await insert_account(session, company, user.id, "5420", default_vat_treatment=treatment, default_vat_rate=0.25 if treatment else None)
  invoice_id = await insert_supplier_invoice(session, company, user.id, supplier_type="eu_business", subtotal=1000, vat_amount=0, reverse_charge=True)
  item = {"quantity": 1, "unit": "st", "unit_price": 1000, "line_total": 1000, "account_number": "5420", "vat_rate": Decimal(0), "vat_amount": 0}
  await insert_supplier_items(session, invoice_id, [item])

  outcome = await _settle(session, company, user, await _row(session, company, user, -1000), invoice_id)

  assert outcome.ok, (outcome.code, outcome.details, outcome.error)
  accounts = {line["account_number"] for line in outcome.preview["expected_lines"]}
  assert {"5420", "2645", "2614", "1930"} <= accounts
  # An account that reports its own basis (ruta 21) gets no 4535/4598 pair beside it.
  assert ({"4535", "4598"} <= accounts, accounts.isdisjoint({"4535", "4598"})) == (has_basis_pair, not has_basis_pair)
