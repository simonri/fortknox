"""Ports of src/lib/agent/intents/__tests__/inbox-bulk-book.test.ts and inbox-bulk-book-large-selection.test.ts. Accounted read a
selection in slices because the ids travelled in a URL; here it is one statement, so its slice counts have no counterpart and
the rows they yielded do."""

from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from api.agent.intents.inbox_bulk_book import inbox_bulk_book
from api.common.db_error import DatabaseError
from api.tests.agent.conftest import insert_row
from api.tests.agent.intent_rows import capture, make_unreadable, prompt, sv
from api.tests.fixtures.pg import Seeded, insert_transaction
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def matched_item(
  session: AsyncSession, tenant: Seeded, amount: int, currency: str = "SEK", amount_sek: int | None = None, rate: Decimal | None = None, **extracted: Any
) -> str:
  tx_id = await insert_transaction(session, tenant.company_id, tenant.user_id, amount=-amount, description="NORDVIND MOLN")
  await session.execute(
    text("UPDATE transactions SET currency = :currency, amount_sek = :sek, exchange_rate = :rate WHERE id = :id"),
    {"id": tx_id, "currency": currency, "sek": None if amount_sek is None else -amount_sek, "rate": rate},
  )
  return await insert_row(
    session, "invoice_inbox_items", company_id=tenant.company_id, user_id=tenant.user_id, matched_transaction_id=tx_id, extracted_data=extracted
  )


async def rendered(session: AsyncSession, tenant: Seeded, currency: str, amount_sek: int | None = None, rate: Decimal | None = None) -> str:
  item_id = await matched_item(
    session,
    tenant,
    500,
    currency,
    amount_sek,
    rate,
    supplier={"name": "Nordvind Molntjänst"},
    invoice={"invoiceDate": "2026-05-12", "currency": currency},
    totals={"total": 500, "vatAmount": None},
  )
  return prompt(inbox_bulk_book, await capture(inbox_bulk_book, session, tenant, item_ids=[item_id]))


class TestBankAmount:
  async def test_renders_a_eur_row_in_eur_beside_its_sek(self, session: AsyncSession, tenant: Seeded) -> None:
    out = await rendered(session, tenant, "EUR", 5750, Decimal("11.5"))
    assert "bank=500 EUR" in out
    assert f"({sv(5750)} SEK)" in out
    assert "bank=500 SEK" not in out

  async def test_says_the_sek_amount_is_missing_when_no_rate_is_stored(self, session: AsyncSession, tenant: Seeded) -> None:
    out = await rendered(session, tenant, "EUR")
    assert "bank=500 EUR" in out
    assert "SEK-belopp saknas" in out
    assert "VÄXELKURS SAKNAS" in out
    assert "bank=500 SEK" not in out

  async def test_derives_the_sek_amount_from_the_rate(self, session: AsyncSession, tenant: Seeded) -> None:
    out = await rendered(session, tenant, "EUR", rate=Decimal("11.5"))
    assert f"bank=500 EUR ({sv(5750)} SEK)" in out
    assert "SEK-belopp saknas" not in out
    assert "VÄXELKURS SAKNAS" not in out

  async def test_renders_a_sek_row_plain(self, session: AsyncSession, tenant: Seeded) -> None:
    out = await rendered(session, tenant, "SEK")
    [line] = [line for line in out.split("\n") if "item_id=" in line]
    assert "bank=500 SEK," in line
    assert "EUR" not in line
    assert "SEK-belopp saknas" not in out
    assert "VÄXELKURS SAKNAS" not in out

  async def test_carries_the_transactions_currency_through_capture(self, session: AsyncSession, tenant: Seeded) -> None:
    item_id = await matched_item(session, tenant, 500, "EUR")
    [item] = (await capture(inbox_bulk_book, session, tenant, item_ids=[item_id]))["items"]
    assert (item["tx_amount"], item["tx_currency"], item["tx_amount_sek"]) == (500, "EUR", None)


async def test_decides_reverse_charge_from_the_sellers_country_not_the_currency(session: AsyncSession, tenant: Seeded) -> None:
  out = await rendered(session, tenant, "EUR", 5750, Decimal("11.5"))
  [rule] = [line for line in out.split("\n") if line.startswith("- MOMS:")]
  for words in ("säljarens land", "aldrig valutan", "har debiterat moms"):
    assert words in rule
  assert "utgå från valuta" not in rule


class TestLargeSelection:
  @pytest.mark.parametrize("count", [100, 101, 512])
  async def test_captures_every_item_once_with_its_bank_row(self, session: AsyncSession, tenant: Seeded, count: int) -> None:
    ids = [await matched_item(session, tenant, n, supplier={"name": f"Leverantör {n}"}, totals={"total": n, "vatAmount": None}) for n in range(1, count + 1)]
    captured = await capture(inbox_bulk_book, session, tenant, item_ids=ids)
    assert captured["bookable_count"] == count
    assert sorted(item["item_id"] for item in captured["items"]) == sorted(ids)
    for item in captured["items"]:
      assert item["merchant_name"] == f"Leverantör {item['total']}"
      assert (item["status"], item["tx_amount"], item["tx_currency"], item["tx_date"]) == ("bookable", item["total"], "SEK", "2026-06-01")

  async def test_reads_a_repeated_id_once(self, session: AsyncSession, tenant: Seeded) -> None:
    item_id = await matched_item(session, tenant, 1)
    assert len((await capture(inbox_bulk_book, session, tenant, item_ids=[item_id, item_id]))["items"]) == 1

  @pytest.mark.parametrize(("table", "column"), [("invoice_inbox_items", "extracted_data"), ("transactions", "exchange_rate")])
  async def test_raises_when_the_items_or_their_bank_rows_cannot_be_read(self, session: AsyncSession, tenant: Seeded, table: str, column: str) -> None:
    item_id = await matched_item(session, tenant, 1)
    await make_unreadable(session, table, column)
    with pytest.raises(DatabaseError):
      await capture(inbox_bulk_book, session, tenant, item_ids=[item_id])

  async def test_reads_no_other_companys_items(self, session: AsyncSession, tenant: Seeded) -> None:
    item_id = await matched_item(session, tenant, 1)
    elsewhere = Seeded(tenant.user_id, uuid4(), tenant.fiscal_period_id)
    assert await capture(inbox_bulk_book, session, elsewhere, item_ids=[item_id]) == {"items": [], "bookable_count": 0}
