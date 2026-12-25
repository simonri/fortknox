"""Port of src/lib/transactions/__tests__/filed-vat-bulk-book.chain.test.ts (4): the bulk-book door's question about a
filed momsperiod through the booking's real dry run (bulk_book.py), the VAT block's real check and the real reading of
the declaration. test_filed_vat_bulk_book_lib.py replaces the dry run, so this is where "the question writes nothing"
and "it asks about the lines the samlingsverifikat would post" are held.

The TS faked the database and recorded every write; here the company, its filed Q3 2026 and its rows are database rows,
and the statements the question sends are watched. A stub on the way makes the question answer None, logged, so what the
VAT impact reads of tax and reports is stood in while they are stubs (voucher_vat_reads).
"""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.cash_accounts.manage import CashAccountOperationContext
from api.models.user import User
from api.tests.banking.categorize_fakes import set_settings
from api.tests.banking.conftest import insert_transaction, replica
from api.tests.banking.ingest_world import statements
from api.tests.ledger.conftest import insert_account, insert_period
from api.tests.vat.conftest import voucher_vat_reads
from api.transactions.bulk_book import bulk_book_transactions
from api.transactions.filed_vat_bulk_book import filed_period_bulk_book_warning
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

filed_vat = pytest.mark.usefixtures("voucher_vat_reads")
__all__ = ["voucher_vat_reads"]

WITH_MOMS = [("6540", 1000, 0), ("2641", 250, 0), ("1930", 0, 1250)]
WITHOUT_MOMS = [("6570", 1250, 0), ("1930", 0, 1250)]


class Log:
  def __init__(self) -> None:
    self.warnings: list[dict[str, Any]] = []

  def bind(self, **_fields: Any) -> "Log":
    return self

  def warning(self, message: str, **fields: Any) -> None:
    self.warnings.append({"message": message, **fields})

  def _quiet(self, *_args: Any, **_fields: Any) -> None:
    return None

  info = debug = error = _quiet


@pytest_asyncio.fixture
async def ctx(session: AsyncSession, company: UUID, user: User) -> CashAccountOperationContext:
  """A kvartalsmoms company with Q3 2026 filed."""
  await set_settings(
    session,
    company,
    entity_type="aktiebolag",
    fiscal_year_start_month=1,
    vat_taxable_base_over_40m=False,
    vat_has_eu_trade=False,
    vat_registered=True,
    moms_period="quarterly",
    accounting_method="accrual",
  )
  await insert_period(session, company, user.id)
  for account in ("1930", "2641", "6540", "6570"):
    await insert_account(session, company, user.id, account)
  await session.execute(
    text("""
      INSERT INTO deadlines (company_id, user_id, title, due_date, deadline_type, tax_deadline_type, tax_period, is_completed, completed_at, status)
      VALUES (:c, :u, 'Moms Q3', '2026-11-12', 'tax', 'moms_quarterly', '2026-Q3', true, :at, 'submitted')
    """),
    {"c": company, "u": user.id, "at": datetime(2026, 11, 11, 12, tzinfo=UTC)},
  )
  return CashAccountOperationContext(session=session, company_id=company, user_id=user.id, log=Log())


async def body(ctx: CashAccountOperationContext, day: str, lines: list[tuple[str, int, int]]) -> dict[str, Any]:
  """Two unbooked card purchases of 625 kr each on `day`, and the lines typed for them."""
  async with replica(ctx.session):
    ids = [
      str(
        await insert_transaction(
          ctx.session, ctx.company_id, ctx.user_id, amount=Decimal(-625), tx_date=date.fromisoformat(day), description=f"Kortköp {n}", currency="SEK"
        )
      )
      for n in (1, 2)
    ]
  return {
    "tx_ids": ids,
    "entry_description": "Kortköp september",
    "manual_lines": [{"account_number": a, "debit_amount": d, "credit_amount": c, "currency": "SEK"} for a, d, c in lines],
  }


def assert_nothing_written(seen: list[str]) -> None:
  verbs = ("INSERT", "UPDATE", "DELETE")
  assert [s for s in seen if s.lstrip().upper().startswith(verbs)] == []


async def test_the_dry_run_this_stands_on_accepts_the_batch_else_every_case_below_is_vacuous(ctx: CashAccountOperationContext) -> None:
  rows = await body(ctx, "2026-09-27", WITH_MOMS)
  async with statements(ctx.session) as seen:
    dry = await bulk_book_transactions(ctx.session, ctx.company_id, ctx.user_id, ctx.log, rows, dry_run=True)
  assert (dry.ok, dry.dry_run) == (True, True), dry
  assert dry.preview is not None
  assert (dry.preview["mode"], dry.preview["tx_date"]) == ("create_new", "2026-09-27")
  assert seen != []
  assert_nothing_written(seen)


@filed_vat
async def test_asks_about_purchases_with_25_percent_moms_dated_in_the_filed_quarter_with_the_rutor_they_move(ctx: CashAccountOperationContext) -> None:
  rows = await body(ctx, "2026-09-27", WITH_MOMS)
  async with statements(ctx.session) as seen:
    warning = await filed_period_bulk_book_warning(ctx, rows)
  assert warning is not None
  assert warning["code"] == "VAT_PERIOD_ALREADY_FILED"
  assert warning["message_sv"] == (
    "Bokningen ändrar underlaget för en momsdeklaration som redan är inlämnad: 2026-Q3 (inlämnad 2026-11-11). Görs bokningen kan deklarationen behöva rättas."
  )
  (period,) = warning["details"]["filed_periods"]
  assert (period["tax_period"], period["rutor_change"]) == ("2026-Q3", {"ruta48": 250, "ruta49": -250})
  assert_nothing_written(seen)


@filed_vat
@pytest.mark.parametrize(("day", "lines"), [("2026-10-20", WITH_MOMS), ("2026-09-27", WITHOUT_MOMS)], ids=["after-the-filed-quarter", "without-moms"])
async def test_asks_nothing_about_purchases_after_the_filed_quarter_or_without_moms_in_it(
  ctx: CashAccountOperationContext, day: str, lines: list[tuple[str, int, int]]
) -> None:
  rows = await body(ctx, day, lines)
  async with statements(ctx.session) as seen:
    assert await filed_period_bulk_book_warning(ctx, rows) is None
  assert ctx.log.warnings == []
  assert_nothing_written(seen)
