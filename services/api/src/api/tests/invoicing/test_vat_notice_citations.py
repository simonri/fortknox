"""src/lib/invoices/__tests__/vat-notice-citations.test.ts (invoicing.delta.12): the statutory notices an invoice prints cite
the provision of the VAT act in force, Mervärdesskattelag (2023:200), that the treatment rests on.

The TS read them with the parser behind `npm run law:refs` (scripts/lib/lagrum.mjs, replaced in Fortknox); ml_refs reads
the forms a notice uses, "ML 6 kap. 33 §" and "ML 6:33" being the same citation, and a named SFS number wherever one is
written, so a citation of the repealed act cannot pass as the current one."""

import re

import pytest
from api.invoices.pdf_parts import PDF_LABELS
from api.invoices.vat_rules import DOMESTIC_REVERSE_CHARGE_NOTICE, EU_GOODS_SUPPLY_NOTICE, EXPORT_GOODS_NOTICE_SV, EXPORT_SERVICES_NOTICE_SV

_ML = "2023:200"
_REF = re.compile(
  r"(?:\bML\b|[Mm]ervärdesskattelag(?:en)?)(?:\s*\((?P<sfs>\d{4}:\d+)\))?\s+(?P<chapter>\d+)(?:\s*kap\.?(?:\s*(?P<section>\d+)\s*§)?|:(?P<short>\d+))"
  + r"|\b(?P<act>(?:19|20)\d{2}:\d{2,4})\b"
)


def ml_refs(text: str) -> list[str]:
  refs = []
  for match in _REF.finditer(text):
    if match["act"]:
      refs.append(f"sfs:{match['act']}")
      continue
    section = match["section"] or match["short"]
    refs.append(f"sfs:{match['sfs'] or _ML}#K{match['chapter']}" + (f"P{section}" if section else ""))
  return refs


both_languages = pytest.mark.parametrize("lang", ["sv", "en"])


class TestInvoiceVatNoticesCiteTheProvisionOfTheCurrentVatAct:
  @both_languages
  def test_a_service_sold_outside_the_eu_cites_the_place_of_supply_rule(self, lang: str) -> None:
    assert ml_refs(PDF_LABELS[lang]["exportServicesNotice"]) == ["sfs:2023:200#K6P33"]

  @both_languages
  def test_goods_exported_outside_the_eu_cite_their_exemption(self, lang: str) -> None:
    assert ml_refs(PDF_LABELS[lang]["exportGoodsNotice"]) == ["sfs:2023:200#K10P64"]

  @both_languages
  def test_an_exempt_sale_cites_the_exemptions_chapter(self, lang: str) -> None:
    assert ml_refs(PDF_LABELS[lang]["exemptNotice"]) == ["sfs:2023:200#K10"]

  def test_the_stored_swedish_notices_cite_the_same_provisions(self) -> None:
    assert ml_refs(EXPORT_SERVICES_NOTICE_SV) == ["sfs:2023:200#K6P33"]
    assert ml_refs(EXPORT_GOODS_NOTICE_SV) == ["sfs:2023:200#K10P64"]
    assert ml_refs(DOMESTIC_REVERSE_CHARGE_NOTICE) == ["sfs:2023:200#K16P13"]
    assert ml_refs(EU_GOODS_SUPPLY_NOTICE) == ["sfs:2023:200#K10P42"]

  @both_languages
  def test_no_label_cites_the_repealed_act(self, lang: str) -> None:
    cited = [ref for label in PDF_LABELS[lang].values() if isinstance(label, str) for ref in ml_refs(label)]
    assert cited
    assert [ref for ref in cited if not ref.startswith("sfs:2023:200")] == []

  def test_the_parser_tells_the_acts_and_the_short_form_apart(self) -> None:
    # Port-only: the reader itself.
    assert ml_refs("ML 6:33 och ML 6 kap. 33 §") == ["sfs:2023:200#K6P33"] * 2
    assert ml_refs("ML (1994:200) 5 kap. 5 §") == ["sfs:1994:200#K5P5"]
    assert ml_refs("enligt lag 1994:200") == ["sfs:1994:200"]
