"""Port of src/lib/invoices/__tests__/pdf-template-gron-teknik.test.ts: the invoice PDF of a grön teknik invoice.

It carries what Skatteverket lists for the invoice: the total and the reduction incl. moms, the cost of the
installation (arbete och material) apart from övriga kostnader, the type of work, the F-skatt statement, the buyer, and
the fastighetsbeteckning or the förening's orgnr with the lägenhetsnummer. The total incl. moms, the förening orgnr and
the seller payout notice are shared with ROT/RUT (#3385); the installation cost split and the base notice are grön
teknik's own.
"""

import re
from typing import Any

from api.invoices.pdf_parts import GRON_TEKNIK_BASE_NOTICE
from api.tests.fixtures.accounted_rows import make_company_settings, make_customer, make_invoice
from api.tests.invoicing.pdf_doc import expect_nothing_past_the_page_edge, lay_out, page_text, pdf_props, tree_text
from api.tests.parties.owner_fakes import encrypt_personnummer

PNR = "199110306645"


def item(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "item-labour",
    "invoice_id": "invoice-1",
    "sort_order": 0,
    "line_type": "product",
    "description": "Montage solceller",
    "quantity": 1,
    "unit": "st",
    "unit_price": 20000,
    "line_total": 20000,
    "vat_rate": 25,
    "vat_amount": 5000,
    "deduction_type": "gron_teknik",
    "deduction_amount": 3750,
    "labor_hours": 24,
    "work_type": "INSTALLATION_SOLCELLER",
    "housing_designation": "Exempelby 1:1",
    "apartment_number": None,
    "brf_org_number": None,
    "created_at": "2026-09-01T00:00:00Z",
    **overrides,
  }


def gron_items() -> list[dict[str, Any]]:
  return [
    item(),
    item(
      id="item-material",
      sort_order=1,
      description="Solpaneler och växelriktare",
      unit_price=60000,
      line_total=60000,
      vat_amount=15000,
      deduction_amount=11250,
      labor_hours=None,
    ),
    item(
      id="item-travel",
      sort_order=2,
      description="Resa",
      unit_price=1000,
      line_total=1000,
      vat_amount=250,
      deduction_type=None,
      deduction_amount=0,
      labor_hours=None,
      work_type=None,
      housing_designation=None,
    ),
  ]


def gron_invoice(**overrides: Any) -> dict[str, Any]:
  return {
    **make_invoice(status="sent", invoice_number="1001", subtotal=81000, vat_amount=20250, total=101250, vat_rate=25),
    "deduction_total": 15000,
    "deduction_personnummer_encrypted": encrypt_personnummer(PNR),
    "deduction_personnummer_last4": PNR[-4:],
    **overrides,
  }


company = make_company_settings(f_skatt=True)
customer = make_customer(name="Kund Privat")


def render_text(invoice: dict[str, Any], items: list[dict[str, Any]], language: str | None = None) -> str:
  # The footer keeps each statutory part whole with no-break spaces.
  return tree_text(pdf_props(invoice, customer, items, company, language=language)).replace(" ", " ")


class TestGronTeknik:
  def test_states_the_total_and_the_reduction_incl_moms_the_buyer_and_the_f_skatt_approval(self) -> None:
    text = render_text(gron_invoice(), gron_items())
    for present in (
      "Totalt inkl. moms",
      "Skattereduktion grön teknik",
      "Kund Privat",
      "19911030-XXXX",
      "Godkänd för F-skatt",
      "Fastighetsbeteckning",
      "Exempelby 1:1",
    ):
      assert present in text
    assert "Skattereduktion ROT/RUT" not in text

  def test_separates_the_installation_cost_from_ovriga_kostnader_and_names_the_type_of_work(self) -> None:
    text = render_text(gron_invoice(), gron_items())
    assert "Arbete och material" in text
    assert "Övriga kostnader" in text
    assert re.search(r"100\s000,00 SEK inkl\. moms", text)
    assert re.search(r"1\s250,00 SEK inkl\. moms", text)
    assert "Grön teknik, Installation av solceller: Montage solceller" in text
    assert "Grön teknik, Installation av solceller: Solpaneler och växelriktare" in text

  def test_replaces_the_labour_only_notice_with_what_the_gron_teknik_base_covers(self) -> None:
    text = render_text(gron_invoice(), gron_items())
    assert GRON_TEKNIK_BASE_NOTICE in text
    assert "Endast arbetskostnad har inkluderats" not in text

  def test_says_the_seller_requests_the_payout_never_the_buyer(self) -> None:
    text = render_text(gron_invoice(), gron_items())
    assert "Säljaren begär utbetalningen från Skatteverket när köparen har betalat sin del" in text
    assert "Köparen ansöker" not in text
    assert "The seller requests the payout from Skatteverket" in render_text(gron_invoice(), gron_items(), "en")

  def test_separates_the_cost_per_installation_type_when_there_are_several(self) -> None:
    items = [
      *gron_items(),
      item(
        id="item-battery",
        sort_order=3,
        description="Batterilager",
        unit_price=40000,
        line_total=40000,
        vat_amount=10000,
        deduction_amount=25000,
        labor_hours=8,
        work_type="INSTALLATION_LAGRING",
      ),
    ]
    text = render_text(gron_invoice(deduction_total=40000), items)
    assert re.search(r"Installation av solceller: 100\s000,00 SEK inkl\. moms", text)
    assert re.search(r"Installation av system för lagring av egenproducerad elenergi: 50\s000,00 SEK inkl\. moms", text)
    # One installation type keeps the single sum.
    assert not re.search(r"Installation av solceller: 100", render_text(gron_invoice(), gron_items()))

  def test_prints_the_forening_orgnr_with_the_lagenhetsnummer_for_a_bostadsratt(self) -> None:
    items = [
      {**i, "housing_designation": None, "apartment_number": "1201", "brf_org_number": "799900-0040"} if i["deduction_type"] else i for i in gron_items()
    ]
    text = render_text(gron_invoice(), items)
    for present in ("Lägenhetsnummer", "1201", "Bostadsrättsföreningens org.nr", "799900-0040"):
      assert present in text

  def test_translates_the_chrome_on_an_english_invoice(self) -> None:
    text = render_text(gron_invoice(), gron_items(), "en")
    for present in (
      "Total incl. VAT",
      "Green technology tax reduction",
      "Labor and material",
      "Green technology, Installation av solceller: Montage solceller",
    ):
      assert present in text

  def test_shares_the_total_the_forening_orgnr_and_the_payout_notice_with_rot_nothing_gron_teknik_only(self) -> None:
    rot_items = [
      item(deduction_type="rot", work_type="EL", deduction_amount=7500, housing_designation=None, apartment_number="1201", brf_org_number="799900-0040")
    ]
    text = render_text(gron_invoice(deduction_total=7500, subtotal=20000, vat_amount=5000, total=25000), rot_items)
    for present in (
      "Skattereduktion ROT/RUT",
      "Totalt inkl. moms",
      "Bostadsrättsföreningens org.nr",
      "799900-0040",
      "Säljaren begär utbetalningen från Skatteverket när köparen har betalat sin del",
      "Endast arbetskostnad har inkluderats",
      "ROT, EL: Montage solceller",
    ):
      assert present in text
    for absent in ("Skattereduktion grön teknik", "Arbete och material", GRON_TEKNIK_BASE_NOTICE):
      assert absent not in text

  def test_a_long_gron_teknik_breakdown_splits_instead_of_running_past_the_page_edge(self) -> None:
    many = [item(id=f"row-{i}", sort_order=i, description=f"Solpanel {i + 1}\nMontage på tak", labor_hours=24 if i == 0 else None) for i in range(36)]
    pages = lay_out(pdf_props(gron_invoice(), customer, many, company))
    expect_nothing_past_the_page_edge(pages)
    assert "Solpanel 36" in "".join(page_text(p) for p in pages)
