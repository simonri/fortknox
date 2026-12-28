"""Port of src/lib/reports/__tests__/reskontra-pdf-template.test.ts: the unit each table of the reskontra PDF is in."""

from collections.abc import Sequence
from decimal import Decimal
from typing import Any

import pypdfium2
import pytest
from api.reports.reskontra_pdf import AGING_COLUMNS, render_reskontra_pdf

pytestmark = pytest.mark.asyncio


def aging(name: str = "Acme AB", **amounts: int) -> dict[str, Any]:
  return {"name": name, **{key: Decimal(amounts.get(key, 0)) for key, _ in AGING_COLUMNS}}


def invoice(number: str = "F001", outstanding: int = 1_000, sek: int | None = 1_000, currency: str = "SEK", counterparty: str = "Acme AB") -> dict[str, Any]:
  return {
    "counterparty": counterparty,
    "invoice_number": number,
    "invoice_date": "2026-05-01",
    "due_date": "2026-06-01",
    "outstanding": Decimal(outstanding),
    "outstanding_sek": None if sek is None else Decimal(sek),
    "currency": currency,
    "days_overdue": 14,
  }


async def render(*invoices: dict[str, Any], unconverted: int = 0, name: str = "Acme AB", **amounts: int) -> bytes:
  return await render_reskontra_pdf(
    title="Kundreskontra",
    counterparty_label="Kund",
    as_of_date="2026-06-15",
    aging=[aging(name, **amounts)],
    totals=aging("Summa", **amounts),
    unpaid_count=max(len(invoices), 1),
    unconverted_fx_count=unconverted,
    invoices=invoices,
    company={"company_name": "Testbolaget AB", "org_number": "5566778899"},
    generated_at="2026-06-15T10:00:00Z",
  )


def text_of(pdf: bytes) -> str:
  assert pdf.startswith(b"%PDF-")
  return " ".join(" ".join(page.get_textpage().get_text_range() for page in pypdfium2.PdfDocument(pdf)).split())


def missing(shown: str, *expected: str) -> Sequence[str]:
  return [text for text in expected if text not in shown]


class TestUnitDisclosure:
  async def test_labels_the_aging_table_as_kronor_even_for_a_kronor_only_company(self) -> None:
    shown = text_of(await render(invoice(), days_1_30=1_000, total_outstanding=1_000))
    assert not missing(shown, "Åldersfördelning per kund (SEK)", "Alla belopp i SEK")

  async def test_a_kronor_only_invoice_table_has_no_bridge_column_and_states_its_unit(self) -> None:
    shown = text_of(await render(invoice(), invoice("F002"), days_1_30=1_000, total_outstanding=1_000))
    assert "UTEST. SEK" not in shown
    assert not missing(shown, "Fakturor (SEK)", "samma enhet som åldersfördelningen ovan")

  async def test_mixed_currencies_show_the_sek_bridge_column_and_both_units(self) -> None:
    pdf = await render(invoice(), invoice("F002", 1_000, 11_475, "EUR"), days_1_30=12_475, total_outstanding=12_475)
    # The bridge at 11.475, and the SEK column's total: the aging summary's figure.
    assert not missing(
      text_of(pdf),
      "Åldersfördelning per kund (SEK)",
      "Fakturor (fakturans valuta)",
      "UTEST. SEK",
      "11 475,00",
      "ingår i åldersfördelningen ovan",
      "blandar valutor",
      "Summa 12 475,00 SEK",
    )

  async def test_an_unconvertible_invoice_is_counted_visibly_instead_of_dropped(self) -> None:
    shown = text_of(await render(invoice(), invoice("F002", 500, None, "USD"), unconverted=1, days_1_30=1_000, total_outstanding=1_000))
    assert not missing(
      shown,
      "F002 2026-05-01 2026-06-01 500,00 saknas 14 USD",
      "1 faktura i utländsk valuta saknar växelkurs",
      "ingår därför inte i åldersfördelningen i SEK ovan",
      'markerade med "saknas" i kolumnen Utest. SEK',
      # It stays out of the SEK column's total: 1 000, not 1 500.
      "Summa 1 000,00 SEK",
    )

  async def test_pluralises_the_note_and_drops_the_column_hint_without_an_invoice_table(self) -> None:
    shown = text_of(await render(unconverted=3, name="Leverantör AB", current=500, total_outstanding=500))
    assert "3 fakturor i utländsk valuta saknar växelkurs" in shown
    assert "utest. sek" not in shown.lower()

  async def test_a_long_name_and_every_column_lay_out(self) -> None:
    long_name = "Ett ovanligt långt kundnamn AB"
    invoices = (invoice(counterparty=long_name), invoice("F002", 1_000, 11_475, "EUR"), invoice("F003", 1_000, None, "USD"))
    shown = text_of(await render(*invoices, unconverted=1, days_1_30=12_475, total_outstanding=12_475))
    assert not missing(shown, long_name, "F001", "F002", "F003")


async def test_a_credit_balance_prints_with_an_ascii_minus() -> None:
  """#1982: the typographic minus is no glyph of every font."""
  shown = text_of(await render(invoice(outstanding=-500, sek=-500), current=-500, total_outstanding=-500))
  assert "-500,00" in shown
  assert "\u2212" not in shown
