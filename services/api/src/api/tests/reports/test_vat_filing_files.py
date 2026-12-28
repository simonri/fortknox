"""Ports of src/lib/reports/__tests__/{vat-manual-filing,vat-eskd-file,vat-declaration-pdf-template}.test.ts."""

from decimal import Decimal
from typing import Any

import httpx
import pytest
from api.common.shared_types import VAT_RUTA_LABELS
from api.reports.vat_declaration_pdf import render_vat_declaration_pdf
from api.reports.vat_eskd_file import build_eskd_file
from api.reports.vat_manual_filing import build_manual_filing_rows
from api.tests.reports.conftest import pdf_text

ORG = "556000-0175"
PERIOD_END = "2025-03-31"


def rutor(**amounts: Any) -> dict[str, Decimal]:
  return {ruta: Decimal(str(amounts.get(ruta, 0))) for ruta in VAT_RUTA_LABELS}


def eskd(org_number: str = ORG, period_end: str = PERIOD_END, **amounts: Any) -> str:
  return build_eskd_file(rutor(**amounts), {"orgNumber": org_number, "periodEnd": period_end})


class TestBuildManualFilingRows:
  def test_lists_only_populated_rutor_plus_48_and_appends_the_49_net_last(self) -> None:
    rows = build_manual_filing_rows(rutor(ruta05=100000, ruta10=25000, ruta48=3200))
    assert [row["ruta"] for row in rows] == ["05", "10", "48", "49"]
    assert rows[-1] == {"ruta": "49", "label": "Moms att betala", "amount": 21800, "isNet": True}

  def test_renders_reverse_charge_rutor_when_set(self) -> None:
    rows = build_manual_filing_rows(rutor(ruta21=5000, ruta24=2000, ruta30=1250, ruta48=1250))
    assert [row["ruta"] for row in rows] == ["21", "24", "30", "48", "49"]
    assert rows[2]["label"] == "Utgående moms 25% (omvänd skattskyldighet)"

  def test_labels_ruta_49_att_betala_when_the_net_is_positive(self) -> None:
    assert build_manual_filing_rows(rutor(ruta10=9300))[-1] == {"ruta": "49", "label": "Moms att betala", "amount": 9300, "isNet": True}

  def test_labels_ruta_49_att_aterfa_when_the_net_is_negative_with_an_absolute_amount(self) -> None:
    assert build_manual_filing_rows(rutor(ruta48=4200))[-1] == {"ruta": "49", "label": "Moms att återfå", "amount": 4200, "isNet": True}

  def test_truncates_each_ruta_to_whole_kronor_and_recomputes_ruta_49_from_the_truncated_values(self) -> None:
    rows = build_manual_filing_rows(rutor(ruta05=1010, ruta10="252.5"))
    assert {row["ruta"]: row["amount"] for row in rows} == {"05": 1010, "10": 252, "48": 0, "49": 252}
    assert [str(row["amount"]) for row in rows] == ["1010", "252", "0", "252"]

  def test_drops_ore_on_the_input_ruta_too_so_a_9_input_vat_does_not_round_up_the_deduction(self) -> None:
    rows = build_manual_filing_rows(rutor(ruta10=300, ruta48="100.9"))
    assert {row["ruta"]: row["amount"] for row in rows} == {"10": 300, "48": 100, "49": 200}

  def test_keeps_ruta_48_and_49_even_when_everything_is_zero(self) -> None:
    rows = build_manual_filing_rows(rutor())
    assert [row["ruta"] for row in rows] == ["48", "49"]
    assert rows[-1] == {"ruta": "49", "label": "Moms att betala", "amount": 0, "isNet": True}

  def test_orders_rutor_by_ascending_ruta_number_with_49_always_last(self) -> None:
    rows = build_manual_filing_rows(rutor(ruta10=50, ruta60=100))
    assert [row["ruta"] for row in rows] == ["10", "48", "60", "49"]
    assert rows[-1]["amount"] == 150


class TestBuildEskdFile:
  def test_emits_the_eskd_header_orgnr_and_period_per_the_skv_file_spec(self) -> None:
    xml = eskd()
    assert xml.split("\r\n")[:5] == [
      '<?xml version="1.0" encoding="ISO-8859-1"?>',
      '<eSKDUpload Version="6.0">',
      "<OrgNr>556000-0175</OrgNr>",
      "<Moms>",
      "<Period>202503</Period>",
    ]
    assert xml.endswith("</Moms>\r\n</eSKDUpload>\r\n")

  def test_maps_rutor_to_their_eskd_tags_exempel_1_moms_att_betala(self) -> None:
    xml = eskd(period_end="2024-01-31", ruta05=100000, ruta10=25000, ruta48=1000)
    for part in (
      "<ForsMomsEjAnnan>100000</ForsMomsEjAnnan>",
      "<MomsUtgHog>25000</MomsUtgHog>",
      "<MomsIngAvdr>1000</MomsIngAvdr>",
      "<MomsBetala>24000</MomsBetala>",
      "<Period>202401</Period>",
    ):
      assert part in xml

  def test_omits_zero_rutor_but_always_emits_momsbetala_exempel_3_inget_att_deklarera(self) -> None:
    xml = eskd()
    assert "<ForsMomsEjAnnan>" not in xml
    assert "<MomsIngAvdr>" not in xml
    assert "<MomsBetala>0</MomsBetala>" in xml

  def test_writes_a_refund_with_a_leading_minus_and_no_plus_sign_exempel_2(self) -> None:
    xml = eskd(period_end="2024-01-31", ruta05=100000, ruta10=25000, ruta48=55000)
    assert "<MomsBetala>-30000</MomsBetala>" in xml
    assert "+" not in xml

  def test_truncates_ore_to_whole_kronor_never_rounds_up(self) -> None:
    xml = eskd(ruta05="100000.99", ruta10="25000.75", ruta48="999.99")
    assert "<ForsMomsEjAnnan>100000</ForsMomsEjAnnan>" in xml
    assert "<MomsUtgHog>25000</MomsUtgHog>" in xml
    assert "<MomsIngAvdr>999</MomsIngAvdr>" in xml
    assert "<MomsBetala>24001</MomsBetala>" in xml

  def test_emits_reverse_charge_and_import_rutor_with_the_correct_tags(self) -> None:
    xml = eskd(ruta21=5000, ruta30=1250, ruta50=10000, ruta60=2000, ruta48=3250)
    assert "<InkopTjanstAnnatEg>5000</InkopTjanstAnnatEg>" in xml
    assert "<MomsInkopUtgHog>1250</MomsInkopUtgHog>" in xml
    assert "<MomsUlagImport>10000</MomsUlagImport>" in xml
    assert "<MomsImportUtgHog>2000</MomsImportUtgHog>" in xml
    assert "<MomsBetala>0</MomsBetala>" in xml

  def test_derives_period_from_the_period_end_month_for_all_period_lengths(self) -> None:
    assert "<Period>202506</Period>" in eskd(period_end="2025-06-30")

  def test_accepts_an_unformatted_org_number_and_normalises_it(self) -> None:
    assert "<OrgNr>556000-0175</OrgNr>" in eskd("5560000175")

  def test_strips_the_century_prefix_from_a_12_digit_org_number(self) -> None:
    assert "<OrgNr>556000-0175</OrgNr>" in eskd("165560000175")

  def test_emits_the_import_block_before_momsingavdr_per_the_skv_radnummer_order(self) -> None:
    xml = eskd(ruta48=3250, ruta50=10000, ruta60=2000, ruta61=120, ruta62=60)
    order = [xml.index(f"<{tag}>") for tag in ("MomsUlagImport", "MomsImportUtgHog", "MomsImportUtgMedel", "MomsImportUtgLag", "MomsIngAvdr")]
    assert order == sorted(order)

  def test_raises_on_an_org_number_without_exactly_10_digits(self) -> None:
    with pytest.raises(ValueError, match="kräver 10 siffror"):
      eskd("12345")

  def test_raises_on_a_malformed_period_end_date(self) -> None:
    with pytest.raises(ValueError, match="Ogiltigt periodslutdatum"):
      eskd(period_end="2025-3")

  def test_ties_out_to_the_pdf_net_for_the_same_rutor(self) -> None:
    amounts = {"ruta05": 100000, "ruta10": 25000, "ruta11": 1200, "ruta48": 3333}
    net = build_manual_filing_rows(rutor(**amounts))[-1]
    signed = -net["amount"] if net["label"] == "Moms att återfå" else net["amount"]
    assert f"<MomsBetala>{signed}</MomsBetala>" in eskd(**amounts)


@pytest.mark.asyncio
async def test_prints_a_negative_ruta_with_an_ascii_minus_the_bundled_font_can_draw() -> None:
  pdf = await render_vat_declaration_pdf(
    rows=[
      {"ruta": "05", "label": "Momspliktig försäljning", "amount": 100000},
      {"ruta": "10", "label": "Utgående moms 25 %", "amount": 25000},
      {"ruta": "48", "label": "Ingående moms att dra av", "amount": -1234},
      {"ruta": "49", "label": "Moms att betala", "amount": 26234, "isNet": True},
    ],
    period={"start": "2026-04-01", "end": "2026-06-30"},
    period_label="April till juni 2026",
    company={"company_name": "Testbolaget AB", "org_number": "5566778899", "vat_number": "SE556677889901"},
    generated_at="2026-08-29T10:00:00Z",
  )
  printed = pdf_text(httpx.Response(200, content=pdf))
  assert "48 Ingående moms att dra av -1 234" in printed
  assert "49 Moms att betala 26 234" in printed
  assert "\u2212" not in printed
  assert "Period: 2026-04-01: 2026-06-30" in printed
