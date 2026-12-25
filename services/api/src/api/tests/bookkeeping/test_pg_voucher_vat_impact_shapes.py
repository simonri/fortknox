"""Port of tests/pg/voucher-vat-impact-shapes.pg.test.ts: the staged create_voucher preview decides whether the
momsdeklaration would read a voucher before it is posted (crm#1447), through a restatement of the momsredovisning shapes
(momsredovisning_shape_of_lines). This pins it to what decides once the voucher is posted: every case below is posted as
a manual verifikat and get_vat_declaration_totals must list exactly the ones the restatement calls a shape, with the
skattekonto accounts read from skattekonto_shape_accounts as the preview reads them. Shape 1 reads the side each line
stands on, so the restatement is given the lines, not only their accounts.

The account lists are the real ones the app passes (VAT_ACCOUNTS and VAT_SETTLEMENT_NET_ACCOUNTS).

While tax's skattekonto_shape_accounts and invoicing's vat_invoice_deferral_shares are stubs, Accounted's own SQL answers
for them (accounted_sql).
"""

from datetime import date
from decimal import Decimal

import pytest
from api.reports.service import VAT_ACCOUNTS, VAT_SETTLEMENT_NET_ACCOUNTS
from api.tax import service as tax_service
from api.tests.fixtures.pg import Line, Seeded, insert_company, insert_fiscal_period, insert_posted_journal_entry, insert_user
from api.tests.vat.conftest import accounted_sql
from api.vat.service import get_vat_declaration_totals, momsredovisning_shape_of_lines
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("accounted_sql")]
__all__ = ["accounted_sql"]

ALL_ACCOUNTS = [*VAT_ACCOUNTS, *VAT_SETTLEMENT_NET_ACCOUNTS]
START, END = date(2026, 1, 1), date(2026, 12, 31)

type Row = tuple[str, float, float]

# Shapes, near misses and ordinary verifikat, the crm#1447 correction first.
CASES: list[list[Row]] = [
  [("5420", 1000.4, 0), ("2645", 0, 1000.4), ("2614", 1000.4, 0), ("2650", 0, 1000), ("3740", 0, 0.4)],
  [("5420", 1000, 0), ("2645", 0, 1000)],
  [("2611", 250, 0), ("2641", 0, 80), ("2650", 0, 170)],
  [("2611", 100, 0), ("2650", 0, 90), ("6570", 0, 10)],
  [("2641", 0, 80), ("1650", 80, 0)],
  [("1630", 300, 0), ("2610", 0, 300)],
  [("2611", 249.6, 0), ("2641", 0, 99.2), ("3740", 0, 0.4), ("1630", 0, 150)],
  [("1630", 25136, 0), ("3980", 0, 25136)],
  [("5410", 400, 0), ("2641", 100, 0), ("1630", 0, 500)],
  [("2650", 150, 0), ("1630", 0, 150)],
  [("1930", 1250, 0), ("3001", 0, 1000), ("2611", 0, 250)],
  [("2645", 25, 0), ("2614", 0, 25), ("4535", 100, 0), ("2440", 0, 100)],
  [("2611", 300, 0), ("2012", 0, 300)],
  # The rest of a partly settled period (Accounted #3646) puts its net on 2650 or 1650
  # either way round. The restatement calls each a net_account_shape
  # (vat-settlement-match.test.ts), so here the SQL must skip them too,
  # whichever side the 2650/1650 line is on.
  [("2641", 0, 250), ("2650", 250, 0)],
  [("2611", 400.4, 0), ("2614", 500.5, 0), ("2645", 0, 500.5), ("1650", 0, 400), ("3740", 0, 0.4)],
  [("2611", 400.4, 0), ("1650", 0, 70), ("2650", 0, 330), ("3740", 0, 0.4)],
  # A sale or a purchase with a same-side 2650/1650 line: no shape. A sale
  # with a 2650 line next to it, its storno, a sale with its VAT on 2650, a
  # grant next to a refund on the skattekonto.
  [("1930", 1350, 0), ("3001", 0, 1000), ("2611", 0, 250), ("2650", 0, 100)],
  [("1930", 0, 1350), ("3001", 1000, 0), ("2611", 250, 0), ("2650", 100, 0)],
  [("1510", 1250, 0), ("3001", 0, 1000), ("2650", 0, 250)],
  [("1630", 30000, 0), ("3980", 0, 24000), ("1650", 0, 6000)],
  # Only 26xx next to a same-side 2650/1650 line, or a zero base line: the
  # shape stays.
  [("2641", 0, 488), ("2650", 0, 891), ("6992", 1379, 0)],
  [("6110", 400, 0), ("2641", 100, 0), ("1650", 50, 0), ("1930", 0, 550)],
  [("1930", 250, 0), ("3001", 0, 0), ("2611", 0, 150), ("2650", 0, 100)],
  # A line against 2650/1650 among others: still the shape.
  [("2611", 1000, 0), ("2641", 0, 400), ("2650", 0, 600), ("2650", 500, 0), ("1930", 0, 500)],
  [("1510", 1000, 0), ("3001", 0, 1000), ("2611", 250, 0), ("2650", 0, 250)],
  [("1930", 1225, 0), ("3001", 0, 1000), ("2611", 0, 250), ("2650", 0, 100), ("3001", 100, 0), ("2611", 25, 0)],
]


def posted_lines(rows: list[Row]) -> list[Line]:
  return [Line(account, Decimal(str(debit)), Decimal(str(credit))) for account, debit, credit in rows]


async def disagreements(session: AsyncSession, entity_type: str) -> list[str]:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id, entity_type=entity_type)
  seeded = Seeded(user_id, company_id, await insert_fiscal_period(session, user_id, company_id))
  ids = [
    str(
      await insert_posted_journal_entry(
        session, seeded, voucher_number=number, entry_date=date(2026, 3, 15), description="voucher impact shape parity", lines=posted_lines(rows)
      )
    )
    for number, rows in enumerate(CASES, start=1)
  ]

  tax_accounts = await tax_service.skattekonto_shape_accounts(session, company_id)
  payload = await get_vat_declaration_totals(session, company_id, START, END, ALL_ACCOUNTS, VAT_ACCOUNTS, VAT_SETTLEMENT_NET_ACCOUNTS)
  shaped = {str(entry["id"]) for entry in payload["settlement_shaped_entries"]}

  found = []
  for entry_id, rows in zip(ids, CASES, strict=True):
    declared = entry_id in shaped
    impact_lines = [
      {"account_number": line.account_number, "debit_amount": line.debit_amount, "credit_amount": line.credit_amount} for line in posted_lines(rows)
    ]
    preview = momsredovisning_shape_of_lines(impact_lines, tax_accounts) is not None
    if declared != preview:
      found.append(f"{entity_type} {'/'.join(account for account, _, _ in rows)}: declaration {declared}, preview {preview}")
  return found


class TestMomsredovisningShapeOfLinesAgreesWithGetVatDeclarationTotals:
  async def test_for_an_aktiebolag(self, session: AsyncSession) -> None:
    assert await disagreements(session, "aktiebolag") == []

  async def test_for_an_enskild_firma_where_2012_is_the_skattekonto_too(self, session: AsyncSession) -> None:
    assert await disagreements(session, "enskild_firma") == []
