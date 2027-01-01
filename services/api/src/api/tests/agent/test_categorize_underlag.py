"""Port of src/lib/agent/categorize/__tests__/underlag.test.ts, on stored rows."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from api.agent.categorize import underlag
from api.agent.categorize.underlag import gather_underlag
from api.tests.agent.conftest import insert_row, second_company
from api.tests.fixtures.pg import Seeded
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def bank_line(session: AsyncSession, tenant: Seeded, **values: Any) -> str:
  defaults = {"company_id": tenant.company_id, "user_id": tenant.user_id, "date": date(2026, 8, 12), "description": "Kortköp", "amount": Decimal(-499)}
  return await insert_row(session, "transactions", **{**defaults, **values})


async def receipt(session: AsyncSession, tenant: Seeded, transaction_id: str, **values: Any) -> str:
  defaults = {
    "company_id": tenant.company_id,
    "user_id": tenant.user_id,
    "matched_transaction_id": transaction_id,
    "image_url": "x",
    "merchant_name": "Biltema",
    "receipt_date": date(2026, 8, 12),
    "total_amount": Decimal(499),
    "vat_amount": Decimal("99.80"),
    "currency": "SEK",
    "is_restaurant": False,
    "is_systembolaget": False,
  }
  return await insert_row(session, "receipts", **{**defaults, **values})


async def inbox_item(session: AsyncSession, tenant: Seeded, transaction_id: str, extracted: dict[str, Any]) -> str:
  return await insert_row(
    session, "invoice_inbox_items", company_id=tenant.company_id, user_id=tenant.user_id, matched_transaction_id=transaction_id, extracted_data=extracted
  )


async def document(session: AsyncSession, tenant: Seeded, extracted: dict[str, Any], company_id: Any = None) -> str:
  return await insert_row(
    session,
    "document_attachments",
    company_id=company_id or tenant.company_id,
    user_id=tenant.user_id,
    storage_path=f"documents/{uuid4()}",
    file_name="a.pdf",
    sha256_hash=uuid4().hex,
    extracted_data=extracted,
  )


async def gathered(session: AsyncSession, tenant: Seeded, transaction_id: str, document_id: str | None = None) -> str:
  return await gather_underlag(session, str(tenant.company_id), transaction_id, document_id)


TELIA = {"supplier": {"name": "Telia"}, "invoice": {"currency": "SEK"}, "totals": {"total": 349}}


class TestGatherUnderlag:
  async def test_renders_a_matched_receipt_with_amount_vat_and_flags(self, session: AsyncSession, tenant: Seeded) -> None:
    line = await bank_line(session, tenant)
    await receipt(session, tenant, line)
    assert await gathered(session, tenant, line) == "Kvitto: Biltema, 2026-08-12, totalt 499 SEK, moms 99.8 SEK."

  async def test_names_a_restaurant_and_systembolaget(self, session: AsyncSession, tenant: Seeded) -> None:
    line = await bank_line(session, tenant)
    await receipt(session, tenant, line, is_restaurant=True, is_systembolaget=True, vat_amount=None)
    assert await gathered(session, tenant, line) == "Kvitto: Biltema, 2026-08-12, totalt 499 SEK, restaurang/representation, Systembolaget."

  async def test_renders_an_inbox_invoice_with_supplier_and_line_items(self, session: AsyncSession, tenant: Seeded) -> None:
    line = await bank_line(session, tenant)
    await inbox_item(
      session,
      tenant,
      line,
      {
        "supplier": {"name": "Vercel Inc"},
        "invoice": {"invoiceDate": "2026-08-01", "currency": "USD"},
        "totals": {"total": 20, "vatAmount": 0},
        "lineItems": [{"description": "Pro plan"}, {"description": "Bandwidth"}],
      },
    )
    assert (
      await gathered(session, tenant, line)
      == 'Faktura/kvitto (inkorg): leverantör Vercel Inc, 2026-08-01, totalt 20 USD, moms 0 USD. Rader: "Pro plan"; "Bandwidth".'
    )

  async def test_renders_the_attached_document_when_its_id_is_given(self, session: AsyncSession, tenant: Seeded) -> None:
    line = await bank_line(session, tenant)
    attached = await document(session, tenant, TELIA)
    assert await gathered(session, tenant, line, attached) == "Bifogat underlag: leverantör Telia, totalt 349 SEK."
    assert await gathered(session, tenant, line) == ""

  async def test_reads_no_other_companys_document(self, session: AsyncSession, tenant: Seeded) -> None:
    line = await bank_line(session, tenant)
    attached = await document(session, tenant, TELIA, company_id=await second_company(session, tenant))
    assert await gathered(session, tenant, line, attached) == ""

  async def test_says_so_when_nothing_could_be_read_and_stops_at_2500_characters(self, session: AsyncSession, tenant: Seeded) -> None:
    line = await bank_line(session, tenant)
    await inbox_item(session, tenant, line, {"totals": {"total": "n/a"}, "lineItems": [{"description": "x" * 3000}]})
    found = await gathered(session, tenant, line)
    assert found.startswith('Faktura/kvitto (inkorg): totalt NaN SEK. Rader: "xxx')
    assert len(found) == 2500

  async def test_is_empty_without_underlag(self, session: AsyncSession, tenant: Seeded) -> None:
    assert await gathered(session, tenant, await bank_line(session, tenant)) == ""

  async def test_a_failing_query_yields_nothing_and_leaves_the_transaction_usable(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    line = await bank_line(session, tenant)
    await receipt(session, tenant, line)
    rows = underlag.db.rows

    async def failing(own: AsyncSession, sql: str, params: Any = None) -> Any:
      return await rows(own, sql.replace("FROM receipts", "FROM no_such_table"), params)

    monkeypatch.setattr(underlag.db, "rows", failing)
    assert await gathered(session, tenant, line) == ""
    monkeypatch.undo()
    assert await gathered(session, tenant, line) != ""
