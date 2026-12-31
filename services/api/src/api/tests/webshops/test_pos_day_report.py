"""The day report PDF (port of src/lib/pos-sales/__tests__/day-report-pdf.test.ts). Accounted checked the PDF header; here the
printed text is read back."""

from typing import Any

import pypdfium2
import pytest
from api.tests.webshops.pos_day_model import pos_day, tender, totals, vat_group
from api.webshop_orders.pos_day_report import PosDayReportInput, pos_day_report_filename, render_pos_day_report

pytestmark = pytest.mark.asyncio

DAY = pos_day(
  sales=totals(261.29, 45.71),
  vatGroups=[vat_group(25, 110.4, 27.6), vat_group(12, 150.89, 18.11)],
  tenders=[tender("card", 189, tips=20), tender("swish", 138)],
  tips=20,
  refunds={"count": 1, "gross": -50},
  receiptCount=3,
  firstReceiptNumber="108764998",
  lastReceiptNumber="108765000",
  firstPaidAt="2026-09-30T11:57:00.789329",
  lastPaidAt="2026-09-30T22:41:07.411247",
  categories=[{"name": "drink", "quantity": 2, "gross": 138, "vat": 27.6}],
  receipts=[
    {"number": "108764998", "kind": "sale", "paidAt": "2026-09-30T11:57:00.789329", "method": "swish", "gross": 138, "tips": 0},
    {"number": "108764999", "kind": "sale", "paidAt": "2026-09-30T12:02:00", "method": "card", "gross": 169, "tips": 20},
    {"number": "108765000", "kind": "refund", "paidAt": "2026-09-30T22:41:07.411247", "method": "card", "gross": -50, "tips": 0},
  ],
  issues=[{"code": "tips_counted_once", "message": "Kvitto 108764999: samma dricks stod på varje rad och räknades en gång"}],
)


async def printed(**overrides: Any) -> str:
  report: dict[str, Any] = {
    "day": DAY,
    "venue_name": "Restaurang Exempel",
    "provider_name": "Kassa AB",
    "company_name": "Exempel AB",
    "org_number": "556677-8899",
    "fetched_at": "2026-10-01T04:15:00.000Z",
    "raw_sha256": "a" * 64,
    "lines": None,
    "voucher_label": None,
    "generated_at": "2026-10-01",
  }
  pdf = await render_pos_day_report(PosDayReportInput(**{**report, **overrides}))
  assert pdf.startswith(b"%PDF-")
  pages = [page.get_textpage().get_text_range() for page in pypdfium2.PdfDocument(pdf)]
  return " ".join("\n".join(pages).replace("\xa0", " ").split())


class TestPosDayReport:
  async def test_prints_a_booked_day_with_the_voucher_lines(self) -> None:
    text = await printed(
      voucher_label="F12",
      lines=[
        {"account_number": "1686", "debit_amount": 327, "credit_amount": 0, "line_description": "Kortbetalningar"},
        {"account_number": "3002", "debit_amount": 0, "credit_amount": 307, "line_description": "Försäljning"},
        {"account_number": "2820", "debit_amount": 0, "credit_amount": 20, "line_description": "Dricks"},
      ],
    )
    for expected in (
      "Restaurang Exempel (Kassa AB)",
      "Affärsdag 2026-09-30 · 3 kvitton (nr 108764998-108765000) · Verifikat F12",
      "Första betalning 11:57 · sista 22:41",
      "Org.nr: 556677-8899",
      "25 % 110,40 27,60 138,00",
      "Summa försäljning 261,29 45,71 307,00",
      "Kort 1 20,00 189,00",
      "Summa betalningar 20,00 327,00",
      "Rabatter 0,00 kr · Returer 1 st, -50,00 kr (redan avdragna från försäljningen).",
      "Kontering, verifikat F12",
      "1686 Kortbetalningar 327,00",
      "Summa 327,00 327,00",
      "samma dricks stod på varje rad",
      "drink 2 27,60 138,00",
      "Kvitton (3)",
      "108765000 22:41 Kort, retur -50,00",
      "hämtad 2026-10-01 04:15 UTC via Fortknox Connect",
      "Genererad 2026-10-01 · Sida 1 av 1",
    ):
      assert expected in text
    assert "a" * 64 in text.replace(" ", "")

  async def test_prints_a_bare_day_without_the_voucher_or_the_company(self) -> None:
    text = await printed(day={**DAY, "receipts": [], "categories": [], "issues": []}, company_name=None, org_number=None)
    assert "Ej bokförd" in text
    for absent in ("Org.nr", "Kontering", "Att granska", "varugrupp"):
      assert absent not in text

  async def test_the_receipts_of_a_long_day_start_on_their_own_page(self) -> None:
    receipts = [{"number": str(n), "kind": "sale", "paidAt": None, "method": "mixed", "gross": 1, "tips": 0} for n in range(26)]
    assert "Sida 2 av 2" in await printed(day={**DAY, "receipts": receipts})

  async def test_names_the_file_after_the_venue_and_the_day(self) -> None:
    assert pos_day_report_filename("2026-09-30", "Café Exempel") == "Dagsrapport_kassa_Café_Exempel_2026-09-30.pdf"
    assert pos_day_report_filename("2026-09-30", "***") == "Dagsrapport_kassa_kassa_2026-09-30.pdf"
