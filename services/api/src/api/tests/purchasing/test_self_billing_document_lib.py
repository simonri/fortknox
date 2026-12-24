"""Ports of src/lib/supplier-invoices/self-billing/__tests__/snapshot.test.ts (11) and pdf.test.ts (7), ported early by
purchasing.delta.10 with the self_billing package.

The TS checked the drawn logo by the PDF's /Subtype /Image; here the PDF's image objects are read with pypdfium2.
"""

import base64
import io
import re
from typing import Any

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c
import pytest
from api.supplier_invoices.due_date import resolve_supplier_invoice_due_date, supplier_payment_terms_days
from api.supplier_invoices.self_billing.branding import load_self_billing_branding
from api.supplier_invoices.self_billing.edit_guard import self_billed_locked_fields
from api.supplier_invoices.self_billing.render import (
  render_self_billing_pdf,
  self_billing_pay_to_lines,
  self_billing_pdf_filename,
  self_billing_vat_summary,
)
from api.supplier_invoices.self_billing.snapshot import (
  build_self_billing_snapshot,
  credit_note_self_billing_snapshot,
  default_self_billing_acceptance_text,
  read_self_billing_snapshot,
)
from PIL import Image

SUPPLIER: dict[str, Any] = {
  "name": "Exempel Energi AB",
  "org_number": "5599887766",
  "vat_number": "SE559988776601",
  "address_line1": "Bruksvägen 2",
  "address_line2": None,
  "postal_code": "662 30",
  "city": "Åmål",
  "country": "SE",
  "bankgiro": "5050-1055",
  "plusgiro": None,
  "iban": "  ",
  "bic": None,
  "clearing_number": "8327",
  "account_number": "123456789",
}
COMPANY: dict[str, Any] = {
  "company_name": "Exempelbolaget AB",
  "org_number": "5566778899",
  "vat_number": "SE556677889901",
  "address_line1": "Storgatan 1",
  "address_line2": None,
  "postal_code": "111 22",
  "city": "Stockholm",
  "country": "SE",
  "self_billing_acceptance_text": None,
}


def snapshot(*, supplier: dict[str, Any] | None = None, company: dict[str, Any] | None = None, ref: str = "A1") -> dict[str, Any]:
  built = build_self_billing_snapshot(supplier={**SUPPLIER, **(supplier or {})}, company={**COMPANY, **(company or {})}, agreement_ref=ref, charges_vat=True)
  assert built.snapshot is not None, built.missing
  return built.snapshot


class TestBuildSelfBillingSnapshot:
  def test_freezes_both_parties_the_payee_the_agreement_and_the_default_clause(self) -> None:
    party = ("org_number", "vat_number", "address_line1", "address_line2", "postal_code", "city", "country")
    assert snapshot(ref=" Flexavtal 2026 ") == {
      "v": 1,
      "seller": {"name": "Exempel Energi AB", **{key: SUPPLIER[key] for key in party}},
      "buyer": {"name": "Exempelbolaget AB", **{key: COMPANY[key] for key in party}},
      # A blank IBAN is no IBAN.
      "pay_to": {"bankgiro": "5050-1055", "plusgiro": None, "iban": None, "bic": None, "clearing_number": "8327", "account_number": "123456789"},
      "agreement_ref": "Flexavtal 2026",
      "acceptance_text": default_self_billing_acceptance_text("Flexavtal 2026"),
      "credits": None,
    }

  def test_prints_the_companys_own_clause_when_it_has_one(self) -> None:
    own = "Godkänd om ingen invändning inom 8 dagar."
    assert snapshot(company={"self_billing_acceptance_text": own})["acceptance_text"] == own

  def test_the_default_clause_names_the_agreement_and_invents_no_objection_period(self) -> None:
    clause = default_self_billing_acceptance_text("Flexavtal 2026")
    assert "Flexavtal 2026" in clause
    assert "självfakturering" in clause
    assert not re.search(r"\d+ dagar", clause)

  def test_names_every_field_ml_17_kap_24_needs_and_the_cards_lack(self) -> None:
    result = build_self_billing_snapshot(
      supplier={**SUPPLIER, "name": " ", "vat_number": None, "city": None},
      company={**COMPANY, "company_name": None, "org_number": "", "postal_code": None},
      agreement_ref="A1",
      charges_vat=True,
    )
    assert result.snapshot is None
    assert result.missing == ["seller.name", "seller.address", "seller.vat_number", "buyer.name", "buyer.org_number", "buyer.address"]

  def test_needs_the_sellers_vat_number_only_when_the_invoice_charges_vat(self) -> None:
    result = build_self_billing_snapshot(supplier={**SUPPLIER, "vat_number": None}, company=COMPANY, agreement_ref="A1", charges_vat=False)
    assert result.snapshot is not None


class TestCreditNoteAndStoredSnapshots:
  CREDITS = {"number": "SF-007", "invoice_date": "2026-09-30"}

  def test_a_credit_note_keeps_the_originals_parties_and_names_the_invoice_it_credits(self) -> None:
    original = snapshot()
    credit = credit_note_self_billing_snapshot(original, self.CREDITS)
    assert credit == {**original, "credits": self.CREDITS}
    assert read_self_billing_snapshot(credit) == credit

  def test_an_unreadable_stored_snapshot_reads_as_none(self) -> None:
    assert read_self_billing_snapshot(None) is None
    assert read_self_billing_snapshot({"v": 2}) is None
    assert credit_note_self_billing_snapshot({"seller": "x"}, {"number": "SF-1", "invoice_date": "2026-01-01"}) is None

  @pytest.mark.parametrize("broken", [{"v": 2}, {"seller": "x"}, {"pay_to": {}}, {"agreement_ref": None}, {"credits": {"number": "SF-1"}}])
  def test_one_broken_field_makes_the_whole_snapshot_unreadable(self, broken: dict[str, Any]) -> None:
    """Not in the TS: the Zod schema is spelled out in Python."""
    assert read_self_billing_snapshot({**snapshot(), **broken}) is None


class TestSelfBilledLockedFields:
  EXISTING = {"is_self_billed": True, "supplier_invoice_number": "SF-007", "invoice_date": "2026-09-30"}

  def test_locks_the_number_and_the_date_of_a_self_billing_invoice(self) -> None:
    changes = {"supplier_invoice_number": "SF-008", "invoice_date": "2026-10-01"}
    assert self_billed_locked_fields(changes, self.EXISTING) == ["supplier_invoice_number", "invoice_date"]

  def test_lets_the_same_values_the_due_date_and_anything_on_an_ordinary_invoice_through(self) -> None:
    assert self_billed_locked_fields({"supplier_invoice_number": "SF-007", "invoice_date": "2026-09-30"}, self.EXISTING) == []
    assert self_billed_locked_fields({}, self.EXISTING) == []
    assert self_billed_locked_fields({"supplier_invoice_number": "X"}, {**self.EXISTING, "is_self_billed": False}) == []


class TestResolveSupplierInvoiceDueDate:
  def test_keeps_a_given_due_date(self) -> None:
    assert resolve_supplier_invoice_due_date("2026-11-15", "2026-09-30", 10) == "2026-11-15"

  def test_adds_the_suppliers_terms_0_included_else_30_days(self) -> None:
    assert resolve_supplier_invoice_due_date(None, "2026-09-30", 10) == "2026-10-10"
    assert resolve_supplier_invoice_due_date(None, "2026-09-30", 0) == "2026-09-30"
    assert resolve_supplier_invoice_due_date("", "2026-12-15", None) == "2027-01-14"
    assert supplier_payment_terms_days(-1) == 30
    assert supplier_payment_terms_days(2.5) == 30


def item(sort_order: int, description: str, amount: float, rate: float, vat: float) -> dict[str, Any]:
  return {
    "sort_order": sort_order,
    "description": description,
    "quantity": 1,
    "unit": "st",
    "unit_price": amount,
    "line_total": amount,
    "vat_rate": rate,
    "vat_amount": vat,
  }


ITEMS = [
  item(0, "Flexintäkt augusti", 17564.15, 0.25, 4391.03),
  item(1, "Handelsavgift", -2107.7, 0.25, -526.92),
  item(2, "Öresavrundning", 0.44, 0, 0),
]


class TestSelfBillingVatSummary:
  def test_sums_base_and_vat_per_rate_from_the_stored_lines_highest_rate_first(self) -> None:
    assert self_billing_vat_summary(ITEMS) == [{"ratePercent": 25, "base": 15456.45, "vat": 3864.11}, {"ratePercent": 0, "base": 0.44, "vat": 0}]

  def test_reads_a_rate_stored_as_a_percentage_the_same_as_a_fraction(self) -> None:
    assert self_billing_vat_summary([{**ITEMS[0], "vat_rate": 25}]) == [{"ratePercent": 25, "base": 17564.15, "vat": 4391.03}]


def test_pay_to_lines_print_the_giros_a_swedish_account_and_iban_with_bic() -> None:
  pay_to = {"bankgiro": "5050-1055", "plusgiro": "12345-6", "iban": "SE4550000000058398257466", "bic": "ESSESESS"}
  assert self_billing_pay_to_lines({**pay_to, "clearing_number": "8327", "account_number": "123456789"}) == [
    "Bankgiro 5050-1055",
    "Plusgiro 12345-6",
    "Bankkonto 8327-123456789",
    "IBAN SE4550000000058398257466, BIC ESSESESS",
  ]
  assert self_billing_pay_to_lines({**dict.fromkeys(pay_to), "clearing_number": "8327", "account_number": None}) == []


def test_pdf_filename_names_the_kind_the_number_and_the_seller() -> None:
  assert self_billing_pdf_filename(number="SF-007", is_credit_note=False, seller_name="Exempel Energi AB") == "Självfaktura SF-007 Exempel Energi AB.pdf"
  assert self_billing_pdf_filename(number="SF-008", is_credit_note=True, seller_name='A/B "X"') == "Kreditfaktura SF-008 A B X.pdf"


def drawn_images(pdf: bytes) -> int:
  doc = pdfium.PdfDocument(pdf)
  try:
    return sum(1 for page in doc for _ in page.get_objects(filter=[pdfium_c.FPDF_PAGEOBJ_IMAGE]))
  finally:
    doc.close()


@pytest.mark.asyncio
class TestRenderSelfBillingPdf:
  async def test_renders_a_pdf_of_the_invoice_and_of_its_credit_note(self) -> None:
    invoice = {
      "supplier_invoice_number": "SF-007",
      "invoice_date": "2026-09-30",
      "due_date": "2026-10-30",
      "delivery_date": None,
      "currency": "SEK",
      "subtotal": 15456.89,
      "vat_amount": 3864.11,
      "total": 19321,
      "is_credit_note": False,
    }
    frozen = snapshot(ref="Flexavtal 2026")
    pdf = await render_self_billing_pdf(invoice=invoice, items=ITEMS, snapshot=frozen)
    assert pdf.startswith(b"%PDF-")

    credit = await render_self_billing_pdf(
      invoice={**invoice, "supplier_invoice_number": "SF-008", "is_credit_note": True},
      items=ITEMS,
      snapshot={**frozen, "credits": {"number": "SF-007", "invoice_date": "2026-09-30"}},
    )
    assert credit.startswith(b"%PDF-")

    # The issuer's logo is drawn when the branding carries one.
    png = io.BytesIO()
    Image.new("RGB", (8, 8), "#336699").save(png, "PNG")
    logo = f"data:image/png;base64,{base64.b64encode(png.getvalue()).decode()}"
    with_logo = await render_self_billing_pdf(
      invoice=invoice, items=ITEMS, snapshot=frozen, branding={"primaryColor": "#1a1a1a", "accentColor": "#666666", "logoUrl": logo}
    )
    assert (drawn_images(with_logo), drawn_images(pdf)) == (1, 0)


@pytest.mark.asyncio
class TestLoadSelfBillingBranding:
  DATA_URL = "data:image/png;base64,iVBORw0KGgo="

  async def test_carries_the_logo_the_company_shows_on_its_own_invoices(self) -> None:
    branding = await load_self_billing_branding({"invoice_primary_color": "#112233", "logo_url": self.DATA_URL})
    assert branding == {"primaryColor": "#112233", "accentColor": "#666666", "logoUrl": self.DATA_URL}

  async def test_leaves_the_logo_out_when_the_company_switched_it_off_or_has_none(self) -> None:
    assert (await load_self_billing_branding({"logo_url": self.DATA_URL, "invoice_show_logo": False}))["logoUrl"] is None
    assert (await load_self_billing_branding({"logo_url": None}))["logoUrl"] is None
    assert (await load_self_billing_branding(None))["logoUrl"] is None
