"""Port of src/lib/agent/intents/__tests__/supplier-invoice-review.test.ts: no amount without its currency, and none that is not
confirmed among the facts the agent is told not to ask about."""

from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from api.agent.intents.supplier_invoice_review import supplier_invoice_review
from api.tests.agent.conftest import insert_row
from api.tests.agent.intent_rows import capture, prompt, sv
from api.tests.fixtures.pg import Seeded
from sqlalchemy.ext.asyncio import AsyncSession

DOCUMENT = "22222222-2222-2222-2222-222222222222"
EUR = {"currency": "EUR", "total_sek": 13800, "exchange_rate": Decimal("11.5")}


def captured(extraction_currency: str | None = "as the invoice", with_rows: bool = False, **invoice: Any) -> dict[str, Any]:
  if extraction_currency == "as the invoice":
    extraction_currency = invoice["currency"]
  earlier = {
    "invoice_number": "F-2026-0031",
    "invoice_date": "2026-04-12",
    "total": 1100,
    "total_sek": 12650 if invoice.get("total_sek") else None,
    "currency": invoice["currency"],
    "exchange_rate": invoice.get("exchange_rate"),
    "status": "paid",
  }
  item = {"description": "Molnlagring maj", "quantity": 1, "unit_price": 960, "line_total": 960, "vat_rate": 25, "account_number": None}
  return {
    "invoice": {
      "id": "i",
      "arrival_number": 7,
      "supplier_invoice_number": "F-2026-0042",
      "invoice_date": "2026-05-12",
      "due_date": "2026-06-11",
      "status": "registered",
      "subtotal": 960,
      "vat_amount": 240,
      "total": 1200,
      "vat_amount_sek": None,
      "total_sek": None,
      "exchange_rate": None,
      "vat_treatment": "standard_25",
      "reverse_charge": False,
      "payment_reference": None,
      "is_credit_note": False,
      "document_id": DOCUMENT,
      **invoice,
    },
    "supplier": {"id": "s", "name": "Nordvind Molntjänst BV", "org_number": None, "vat_number": "NL123456789B01", "country": "NL"},
    "items": [item] if with_rows else [],
    "recent_invoices_from_supplier": [earlier] if with_rows else [],
    "inbox_extraction": {
      "supplier": {"name": "Nordvind Molntjänst BV", "orgNumber": None, "vatNumber": "NL123456789B01"},
      "invoice": {"currency": extraction_currency},
      "totals": {"subtotal": 960, "vatAmount": 240, "total": 1200},
      "vatBreakdown": [{"rate": 25, "base": 960, "amount": 240}],
    },
    "document_extraction": None,
  }


def render(**given: Any) -> str:
  return prompt(supplier_invoice_review, captured(**given))


def amount_line(out: str) -> str:
  return next(line for line in out.split("\n") if line.startswith("- Belopp:"))


def known_facts(out: str) -> str:
  """What stands under the "fråga INTE om dessa" header."""
  return out[out.index("KÄNDA FAKTA från") :].split("\n\n")[0]


class TestCurrency:
  def test_renders_a_eur_invoice_in_eur_with_its_sek_beside_it(self) -> None:
    out = render(**EUR, vat_amount_sek=2760)
    assert amount_line(out) == f"- Belopp: {sv(1200)} EUR (moms {sv(240)} EUR)"
    assert f"I SEK (bokföringen sker i SEK): {sv(13800)} SEK (moms {sv(2760)} SEK), växelkurs 11.5" in out

  def test_derives_the_sek_amount_from_the_rate(self) -> None:
    out = render(currency="EUR", exchange_rate=Decimal("11.5"))
    assert f"I SEK (bokföringen sker i SEK): {sv(13800)} SEK" in out
    assert "SEK-BELOPP SAKNAS" not in out

  def test_says_the_sek_amount_is_missing_when_no_rate_is_stored(self) -> None:
    out = render(currency="EUR")
    assert amount_line(out) == f"- Belopp: {sv(1200)} EUR (moms {sv(240)} EUR)"
    assert "SEK-BELOPP SAKNAS" in out
    assert f"{sv(1200)} EUR är INTE {sv(1200)} SEK" in out
    assert "Attestera inte på det nominella beloppet" in out

  def test_carries_the_currency_into_the_known_facts(self) -> None:
    facts = known_facts(render(**EUR, vat_amount_sek=2760))
    assert f"- Total (PDF): {sv(1200)} EUR" in facts
    assert f"- Moms (PDF): {sv(240)} EUR" in facts
    assert f"- Momsuppdelning: 25%: {sv(240)} EUR" in facts
    assert facts.count(sv(1200)) == facts.count(f"{sv(1200)} EUR")

  def test_keeps_an_amount_without_a_currency_out_of_the_known_facts(self) -> None:
    out = render(**EUR, extraction_currency=None)
    facts = known_facts(out)
    assert "- Leverantör (PDF): Nordvind Molntjänst BV" in facts
    for label in ("Total (PDF)", "Moms (PDF)", "Momsuppdelning"):
      assert label not in facts
    for words in (
      "EJ BEKRÄFTADE BELOPP",
      f"- Total (PDF): {sv(1200)} (valuta okänd)",
      "Extraktionen anger ingen valuta",
      "Behandla det ALDRIG som kronor",
      f"gnubok_get_document_content(document_id={DOCUMENT})",
    ):
      assert words in out
    assert f"Total (PDF): {sv(1200)} SEK" not in out

  def test_flags_a_currency_conflict(self) -> None:
    out = render(**EUR, extraction_currency="USD")
    assert "Total (PDF)" not in known_facts(out)
    for words in ("EJ BEKRÄFTADE BELOPP", "VALUTAKONFLIKT", "registrerad i EUR men underlaget anger USD", f"- Total (PDF): {sv(1200)} USD"):
      assert words in out

  def test_an_extracted_amount_that_is_no_number_is_unknown(self) -> None:
    given = captured(**EUR)
    given["inbox_extraction"]["totals"] = {"total": "12,50", "vatAmount": "1250.5"}
    given["inbox_extraction"]["vatBreakdown"] = [{"rate": 25, "amount": {}}]
    facts = known_facts(prompt(supplier_invoice_review, given))
    assert "- Total (PDF): ?\n" in facts
    assert f"- Moms (PDF): {sv(1250.5)} EUR" in facts
    assert "- Momsuppdelning: 25%: ?" in facts

  def test_renders_a_sek_invoice_plain(self) -> None:
    out = render(currency="SEK", with_rows=True)
    assert amount_line(out) == f"- Belopp: {sv(1200)} SEK (moms {sv(240)} SEK)"
    for words in ("I SEK (bokföringen sker i SEK)", "SEK-BELOPP SAKNAS", "EJ BEKRÄFTADE BELOPP", "VALUTAKONFLIKT", "valuta okänd"):
      assert words not in out
    assert f"- Total (PDF): {sv(1200)} SEK" in known_facts(out)
    assert f"  • Molnlagring maj: {sv(960)} SEK (25%)" in out
    assert f"F-2026-0031 (2026-04-12, paid): {sv(1100)} SEK" in out

  def test_labels_the_rows_and_the_history_in_the_invoices_currency(self) -> None:
    out = render(**EUR, with_rows=True)
    assert f"  • Molnlagring maj: {sv(960)} EUR (25%)" in out
    assert f"F-2026-0031 (2026-04-12, paid): {sv(1100)} EUR ({sv(12650)} SEK)" in out
    assert f"{sv(960)} SEK" not in out

  def test_tells_the_agent_a_foreign_invoice_is_booked_in_sek(self) -> None:
    out = render(**EUR)
    for words in ("bokföringen sker i SEK", "Ett belopp utan angiven valuta är inte ett SEK-belopp", "Jämför i SEK när valutorna skiljer sig åt"):
      assert words in out


@pytest.mark.asyncio
class TestCapture:
  async def test_reads_the_invoice_its_rows_and_what_surrounds_it(self, session: AsyncSession, tenant: Seeded) -> None:
    owner = {"company_id": tenant.company_id, "user_id": tenant.user_id}
    supplier_id = await insert_row(session, "suppliers", **owner, name="Nordvind Molntjänst BV", country="NL")
    dates = {"due_date": date(2026, 6, 11), "supplier_id": supplier_id, "currency": "EUR", "exchange_rate": Decimal("11.5")}
    document_id = await insert_row(
      session, "document_attachments", **owner, storage_path="a", file_name="a.pdf", sha256_hash="a", extracted_data={"totals": {"total": 1200}}
    )
    invoice_id = await insert_row(
      session,
      "supplier_invoices",
      **owner,
      **dates,
      invoice_date=date(2026, 5, 12),
      arrival_number=7,
      supplier_invoice_number="F-2026-0042",
      subtotal=960,
      vat_amount=240,
      vat_amount_sek=2760,
      total=1200,
      total_sek=13800,
      document_id=document_id,
    )
    await insert_row(
      session, "supplier_invoice_items", supplier_invoice_id=invoice_id, description="Molnlagring", account_number="6540", line_total=960, unit_price=960
    )
    await insert_row(
      session,
      "supplier_invoices",
      **owner,
      **dates,
      invoice_date=date(2026, 4, 12),
      arrival_number=6,
      supplier_invoice_number="F-2026-0031",
      total=1100,
      total_sek=12650,
      status="paid",
    )
    found = await capture(supplier_invoice_review, session, tenant, supplier_invoice_id=invoice_id)
    invoice = found["invoice"]
    assert {key: invoice[key] for key in ("currency", "total", "total_sek", "vat_amount_sek", "exchange_rate", "document_id")} == {
      "currency": "EUR",
      "total": 1200,
      "total_sek": 13800,
      "vat_amount_sek": 2760,
      "exchange_rate": Decimal("11.5"),
      "document_id": document_id,
    }
    assert found["supplier"]["name"] == "Nordvind Molntjänst BV"
    assert [(item["description"], item["account_number"]) for item in found["items"]] == [("Molnlagring", "6540")]
    assert found["recent_invoices_from_supplier"] == [
      {
        "invoice_number": "F-2026-0031",
        "invoice_date": "2026-04-12",
        "total": 1100,
        "total_sek": 12650,
        "currency": "EUR",
        "exchange_rate": Decimal("11.5"),
        "status": "paid",
      }
    ]
    assert (found["inbox_extraction"], found["document_extraction"]) == (None, {"totals": {"total": 1200}})

  async def test_an_invoice_that_is_not_the_companys_is_not_found(self, session: AsyncSession, tenant: Seeded) -> None:
    found = await capture(supplier_invoice_review, session, tenant, supplier_invoice_id=DOCUMENT)
    assert found["invoice"] is None
    assert "fakturan kunde inte hittas" in prompt(supplier_invoice_review, found)
