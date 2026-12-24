"""Port of src/lib/vat/__tests__/rc-basis-supplier-default.test.ts: where Korrigera starts the supplier type of an FK004 row
(crm#1431). A service from another EU country is ruta 21 (4535), from outside the EU ruta 22 (4531), ML 6 kap. 34 §. Unknown
starts on nothing. Its rcGapClassification cases are the web's (apps/web/src/lib/vat/rc-basis-gap-classification.test.ts)."""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import Seeded, insert_posted_journal_entry, insert_transaction
from api.tests.vat.conftest import Filer, MakeFiler
from api.vat.rc_basis_supplier_default import (
  directory_supplier_default,
  preselected_supplier_type_for_country,
  rc_basis_supplier_defaults,
  supplier_card_default,
)
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError


@pytest.mark.parametrize(
  ("country", "supplier_type"),
  [
    ("US", "non_eu_business"),
    ("GB", "non_eu_business"),
    ("NO", "non_eu_business"),
    ("IE", "eu_business"),
    ("DE", "eu_business"),
    ("EL", "eu_business"),
    ("ie", "eu_business"),
    # Sweden is asked, unknown is asked.
    ("SE", None),
    ("Sverige", None),
    (None, None),
    ("", None),
    ("not a country", None),
  ],
)
def test_a_country_starts_the_picker(country: str | None, supplier_type: str | None) -> None:
  assert preselected_supplier_type_for_country(country) == supplier_type


def card(country: str | None, vat_number: str | None, supplier_type: str) -> Any:
  return supplier_card_default({"country": country, "vat_number": vat_number, "supplier_type": supplier_type})


class TestSupplierCardDefault:
  def test_reads_the_card_country_first(self) -> None:
    assert card("US", None, "non_eu_business") == {"supplierType": "non_eu_business", "country": "US", "source": "supplier_card"}
    assert card("IE", "IE9999999WH", "eu_business") == {"supplierType": "eu_business", "country": "IE", "source": "supplier_card"}

  def test_reads_the_vat_number_prefix_when_the_card_has_no_country(self) -> None:
    assert card(None, "DE123456789", "swedish_business") == {"supplierType": "eu_business", "country": "DE", "source": "supplier_card"}

  def test_reads_a_chosen_supplier_type_when_the_card_names_no_country(self) -> None:
    assert card(None, None, "non_eu_business") == {"supplierType": "non_eu_business", "country": None, "source": "supplier_card"}

  def test_says_nothing_for_the_default_type_alone_a_swedish_card_or_one_that_contradicts_itself(self) -> None:
    assert card(None, None, "swedish_business") is None
    assert card("SE", "SE556677889901", "swedish_business") is None
    assert card("SE", None, "non_eu_business") is None
    assert card("US", None, "eu_business") is None
    assert supplier_card_default(None) is None


class TestDirectorySupplierDefault:
  @pytest.mark.parametrize("text", ["GitHub, Inc. · INV100000001", "GITHUB, INC.", "PAYPAL *GITHUB INC", "Rättelse: GitHub, Inc."])
  def test_starts_a_github_purchase_outside_the_eu(self, text: str) -> None:
    assert directory_supplier_default([text]) == {"supplierType": "non_eu_business", "country": "US", "source": "directory"}

  def test_starts_an_adobe_purchase_billed_from_ireland_on_eu(self) -> None:
    assert directory_supplier_default(["ADOBE SYSTEMS SOFTWARE"]) == {"supplierType": "eu_business", "country": "IE", "source": "directory"}

  @pytest.mark.parametrize("text", ["OpenAI dec 25", "ANTHROPIC CLAUDE", "VERCEL INC"])
  def test_starts_nothing_for_a_vendor_the_catalog_and_the_directory_disagree_on(self, text: str) -> None:
    assert directory_supplier_default([text]) is None

  @pytest.mark.parametrize("texts", [["LOVABLE"], ["KLARNA"], ["Konsultarvode okt"], [None, ""]])
  def test_starts_nothing_for_a_swedish_merchant_a_payment_rail_or_an_unknown_text(self, texts: list[str | None]) -> None:
    assert directory_supplier_default(texts) is None

  def test_reads_the_texts_in_order(self) -> None:
    for texts, country in [(["GITHUB", "Adobe licens"], "US"), ([None, "Kortköp", "Adobe licens"], "IE")]:
      found = directory_supplier_default(texts)
      assert found is not None
      assert found["country"] == country


@pytest.mark.asyncio
class TestRcBasisSupplierDefaults:
  async def _post(self, seeded: Seeded, filer: Filer, number: int, description: str, source_type: str, source_id: UUID | None = None) -> UUID:
    return await insert_posted_journal_entry(
      filer.session,
      seeded,
      voucher_number=number,
      description=description,
      source_type=source_type,
      source_id=source_id,
      entry_date=date(2026, 3, 2),
      legacy_import=True,
    )

  async def test_reads_the_bank_row_the_supplier_card_and_the_description_of_each_verifikat(self, filer: Filer, make_filer: MakeFiler) -> None:
    session, company = filer.session, filer.company_id
    await filer.years(("2026-01-01", "2026-12-31"))
    year = (await session.execute(text("SELECT id FROM fiscal_periods WHERE company_id = :c"), {"c": company})).scalar_one()
    seeded = Seeded(filer.user_id, company, year)
    bank_row = await insert_transaction(session, company, filer.user_id, description="KORTKOP")
    await session.execute(text("UPDATE transactions SET merchant_name = 'GITHUB, INC.' WHERE id = :id"), {"id": bank_row})
    supplier, invoice = uuid4(), uuid4()
    await session.execute(
      text("INSERT INTO suppliers (id, user_id, company_id, name, supplier_type, country) VALUES (:id, :u, :c, 'Leverancier BV', 'eu_business', 'NL')"),
      {"id": supplier, "u": filer.user_id, "c": company},
    )
    await session.execute(
      text(
        "INSERT INTO supplier_invoices (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, total)"
        + " VALUES (:id, :u, :c, :s, 1, '12', '2026-03-02', '2026-04-01', 100)"
      ),
      {"id": invoice, "u": filer.user_id, "c": company, "s": supplier},
    )
    await session.execute(text("SET LOCAL session_replication_role = replica"))
    bank = await self._post(seeded, filer, 1, "Kortköp", "bank_transaction", bank_row)
    registered = await self._post(seeded, filer, 2, "Leverantörsfaktura 12", "supplier_invoice_registered", invoice)
    imported = await self._post(seeded, filer, 3, "Adobe jan", "import")
    unknown = await self._post(seeded, filer, 4, "Verifikat 9", "manual")
    await session.execute(text("SET LOCAL session_replication_role = origin"))

    ids = [bank, registered, imported, unknown, bank]
    assert await rc_basis_supplier_defaults(session, company, ids) == {
      str(bank): {"supplierType": "non_eu_business", "country": "US", "source": "directory"},
      str(registered): {"supplierType": "eu_business", "country": "NL", "source": "supplier_card"},
      str(imported): {"supplierType": "eu_business", "country": "IE", "source": "directory"},
    }
    # Every read is scoped to the company.
    other = await make_filer()
    assert await rc_basis_supplier_defaults(session, other.company_id, ids) == {}

  async def test_reads_nothing_for_an_empty_list(self) -> None:
    unread: Any = None
    assert await rc_basis_supplier_defaults(unread, uuid4(), []) == {}

  async def test_raises_a_failed_read_to_the_caller(self, filer: Filer) -> None:
    await filer.session.execute(text("ALTER TABLE journal_entries RENAME TO journal_entries_gone"))
    with pytest.raises(DBAPIError):
      await rc_basis_supplier_defaults(filer.session, filer.company_id, [uuid4()])
