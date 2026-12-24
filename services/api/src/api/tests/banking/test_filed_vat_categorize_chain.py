"""Port of src/lib/transactions/__tests__/filed-vat-categorize.chain.test.ts (3): the dashboard categorize door's
question about a filed momsperiod through the booking's real dry run (categorize_core), the VAT block's real check and the
real reading of the declaration. test_filed_vat_categorize_lib.py replaces the dry run, so this is where "the question
writes nothing" and "it asks about the lines the booking would post" are held.

The company, its filed Q3 2026 and its row are database rows, and the statements sent are watched.
filed_vat_periods_of_dates and filed_period_voucher_warning are vat's stubs, which make the question answer None, logged,
so the cases that go through them are needs_stub; the dry run they stand on is held live.
"""

from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from api.cash_accounts.manage import CashAccountOperationContext
from api.tests.banking.conftest import insert_transaction, replica
from api.tests.banking.ingest_world import statements
from api.tests.banking.test_filed_vat_bulk_book_chain import assert_nothing_written, ctx, filed_vat
from api.transactions.categorize_core import categorize_transaction
from api.transactions.filed_vat_categorize import filed_period_categorize_warning

pytestmark = pytest.mark.asyncio
__all__ = ["ctx"]

WITH_MOMS = {"is_business": True, "category": "expense_software", "vat_treatment": "standard_25"}
WITHOUT_MOMS = {"is_business": True, "category": "expense_bank_fees"}


async def purchase(ctx: CashAccountOperationContext, day: str) -> str:
  """One unbooked card purchase of 625 kr on `day`."""
  async with replica(ctx.session):
    return str(await insert_transaction(ctx.session, ctx.company_id, ctx.user_id, amount=Decimal(-625), tx_date=date.fromisoformat(day), currency="SEK"))


async def ask(ctx: CashAccountOperationContext, tx_id: str, booking: dict[str, Any]) -> Any:
  return await filed_period_categorize_warning(ctx.session, ctx.user_id, ctx.company_id, tx_id, booking, on_booked="update_flags", log=ctx.log)


async def test_the_dry_run_this_stands_on_builds_the_purchase_with_its_moms_and_writes_nothing(ctx: CashAccountOperationContext) -> None:
  t = await purchase(ctx, "2026-09-27")
  async with statements(ctx.session) as seen:
    dry = await categorize_transaction(ctx.session, ctx.user_id, ctx.company_id, t, WITH_MOMS, on_booked="update_flags", dry_run=True, log=ctx.log)
  assert dry["ok"] is True, dry
  assert dry["preview"]["would_create_journal_entry"] is True
  assert ("2641", 125) in [(ln["account_number"], ln["debit_amount"]) for ln in dry["preview"]["lines"]]
  assert_nothing_written(seen)


@filed_vat
async def test_asks_about_a_purchase_with_25_percent_moms_dated_in_the_filed_quarter_with_the_rutor_it_moves(ctx: CashAccountOperationContext) -> None:
  t = await purchase(ctx, "2026-09-27")
  async with statements(ctx.session) as seen:
    warning = await ask(ctx, t, WITH_MOMS)
  assert warning is not None
  assert warning["code"] == "VAT_PERIOD_ALREADY_FILED"
  assert warning["message_sv"] == (
    "Bokningen ändrar underlaget för en momsdeklaration som redan är inlämnad: 2026-Q3 (inlämnad 2026-11-11). Bokförs raden kan deklarationen behöva rättas."
  )
  (period,) = warning["details"]["filed_periods"]
  assert (period["tax_period"], period["rutor_change"]) == ("2026-Q3", {"ruta48": 125, "ruta49": -125})
  assert_nothing_written(seen)


@filed_vat
@pytest.mark.parametrize(("day", "booking"), [("2026-10-20", WITH_MOMS), ("2026-09-27", WITHOUT_MOMS)], ids=["after-the-filed-quarter", "without-moms"])
async def test_asks_nothing_about_a_purchase_after_the_filed_quarter_or_without_moms_in_it(
  ctx: CashAccountOperationContext, day: str, booking: dict[str, Any]
) -> None:
  t = await purchase(ctx, day)
  async with statements(ctx.session) as seen:
    assert await ask(ctx, t, booking) is None
  assert ctx.log.warnings == []
  assert_nothing_written(seen)
