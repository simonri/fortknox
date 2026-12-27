"""Port of src/lib/invoices/__tests__/gron-teknik-file.test.ts (7 cases, invoicing.api.23): build_gron_teknik_file, schema V1
(skattered/begaran/1.0). The first case rebuilds Skatteverket's own example file Gronteknik_V1.0.xml from an invoice: a charging
point in a bostadsrätt, Kostnad 20 000, OvrigKostnad 5 000, BetaltBelopp 10 000, BegartBelopp 10 000. The 600-file parity is
tests/parity/invoicing/test_parity_invoicing.py."""

import re
from typing import Any

from api.invoices.gron_teknik_file import GRON_TEKNIK_MAX_ARENDEN_PER_FILE, build_gron_teknik_file
from api.tests.fixtures.accounted_rows import make_invoice
from api.tests.parties.owner_fakes import encrypt_personnummer

# Synthetic test identities from Skatteverket's official example files.
PNR = "199110306645"
UTFORARE = "165566778899"
TODAY = "2026-11-23"


def line(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "item-labour",
    "invoice_id": "invoice-1",
    "sort_order": 0,
    "line_type": "product",
    "description": "Montage laddbox",
    "quantity": 1,
    "unit": "st",
    "unit_price": 16000,
    "line_total": 16000,
    "vat_rate": 25,
    "vat_amount": 4000,
    "deduction_type": "gron_teknik",
    "deduction_amount": 10000,
    "labor_hours": 20,
    "work_type": "INSTALLATION_LADDPUNKT",
    "housing_designation": None,
    "apartment_number": "1201",
    "brf_org_number": "799900-0040",
    "created_at": "2026-03-01T00:00:00Z",
    **overrides,
  }


HOUSE = {"apartment_number": None, "brf_org_number": None, "housing_designation": "Exempelby 1:1"}
TRAVEL = line(
  id="item-travel",
  sort_order=1,
  description="Resa och maskiner",
  unit_price=4000,
  line_total=4000,
  vat_amount=1000,
  deduction_type=None,
  deduction_amount=0,
  labor_hours=None,
  work_type=None,
  apartment_number=None,
  brf_org_number=None,
)


def gron_invoice(items: list[dict[str, Any]] | None = None, **overrides: Any) -> dict[str, Any]:
  rows = items if items is not None else [line(), TRAVEL]
  deduction = sum(i["deduction_amount"] or 0 for i in rows)
  total = sum(i["line_total"] + i["vat_amount"] for i in rows)
  return make_invoice(
    **{
      "id": "invoice-1",
      "invoice_number": "123456",
      "status": "paid",
      "paid_at": "2026-03-17T10:00:00Z",
      "total": total,
      "deduction_total": deduction,
      "paid_amount": total - deduction,
      "deduction_personnummer_encrypted": encrypt_personnummer(PNR),
      "deduction_personnummer_last4": PNR[-4:],
      "items": rows,
      **overrides,
    }
  )


def build(*invoices: dict[str, Any], name: str = "GT", today: str = TODAY) -> dict[str, Any]:
  return build_gron_teknik_file(name=name, utforare=UTFORARE, invoices=invoices, today=today)


def blockers(result: dict[str, Any]) -> list[tuple[str, str]]:
  return [(b["invoice_id"], b["code"]) for b in result["blockers"]]


class TestBuildGronTeknikFile:
  def test_rebuilds_skatteverkets_example_file_from_a_charging_point_invoice(self) -> None:
    result = build(gron_invoice(), name="GrönTeknik")
    assert result["blockers"] == []
    assert result["xml"] == "\n".join(
      [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<Begaran xmlns="http://xmls.skatteverket.se/se/skatteverket/skattered/begaran/1.0">',
        "\t<NamnPaBegaran>GrönTeknik</NamnPaBegaran>",
        "\t<TypAvBegaran>GRON_TEKNIK</TypAvBegaran>",
        f"\t<Utforare>{UTFORARE}</Utforare>",
        "\t<Arende>",
        "\t\t<FakturaNr>123456</FakturaNr>",
        f"\t\t<Kopare>{PNR}</Kopare>",
        "\t\t<Fastighet>",
        "\t\t\t<LagenhetsNr>1201</LagenhetsNr>",
        "\t\t\t<BrfOrgNr>167999000040</BrfOrgNr>",
        "\t\t</Fastighet>",
        "\t\t<UtfortArbete>",
        "\t\t\t<TypAvUtfortArbete>INSTALLATION_LADDPUNKT</TypAvUtfortArbete>",
        "\t\t\t<AntalTimmar>20</AntalTimmar>",
        "\t\t\t<Kostnad>20000</Kostnad>",
        "\t\t</UtfortArbete>",
        "\t\t<OvrigKostnad>5000</OvrigKostnad>",
        "\t\t<Betalningsdatum>2026-03-17</Betalningsdatum>",
        "\t\t<BetaltBelopp>10000</BetaltBelopp>",
        "\t\t<BegartBelopp>10000</BegartBelopp>",
        "\t</Arende>",
        "</Begaran>",
      ]
    )
    assert (result["requested_total"], result["file_name"]) == (10000, "gron_teknik_begaran_2026-11-23.xml")
    assert result["arenden"] == [
      {
        "invoice_id": "invoice-1",
        "invoice_number": "123456",
        "personnummer_last4": "6645",
        "betalnings_datum": "2026-03-17",
        "work_type": "INSTALLATION_LADDPUNKT",
        "kostnad": 20000,
        "betalt_belopp": 10000,
        "begart_belopp": 10000,
      }
    ]

  def test_makes_one_arende_per_installation_type_and_states_ovrig_kostnad_once(self) -> None:
    solar = line(
      id="item-solar",
      sort_order=2,
      description="Solpaneler med montage",
      unit_price=40000,
      line_total=40000,
      vat_amount=10000,
      deduction_amount=7500,
      labor_hours=30,
      work_type="INSTALLATION_SOLCELLER",
      **HOUSE,
    )
    result = build(gron_invoice([line(**HOUSE), TRAVEL, solar]))
    assert result["blockers"] == []
    # Skatteverket's list order: solar panels first.
    assert [(a["work_type"], a["kostnad"], a["betalt_belopp"], a["begart_belopp"]) for a in result["arenden"]] == [
      ("INSTALLATION_SOLCELLER", 50000, 42500, 7500),
      ("INSTALLATION_LADDPUNKT", 20000, 10000, 10000),
    ]
    assert result["requested_total"] == 17500
    xml = result["xml"]
    assert (xml.count("<Arende>"), xml.count("<UtfortArbete>")) == (2, 2)
    assert re.findall(r"<OvrigKostnad>(\d+)</OvrigKostnad>", xml) == ["5000", "0"]
    assert "<Fastighetsbeteckning>Exempelby 1:1</Fastighetsbeteckning>" in xml
    assert "<LagenhetsNr>" not in xml

  def test_escapes_text_and_cuts_faktura_nr_and_namn_pa_begaran_to_the_schema_lengths(self) -> None:
    items = [line(**{**HOUSE, "housing_designation": "Ö & Å 1:<2>"}), TRAVEL]
    xml = build(gron_invoice(items, invoice_number="123456789012345678901234"), name="Begäran <mars> & april")["xml"]
    assert "<NamnPaBegaran>Begäran &lt;mars&gt; &amp;</NamnPaBegaran>" in xml
    assert "<FakturaNr>12345678901234567890</FakturaNr>" in xml
    assert "<Fastighetsbeteckning>Ö &amp; Å 1:&lt;2&gt;</Fastighetsbeteckning>" in xml

  def test_keeps_one_payment_year_per_file(self) -> None:
    later = gron_invoice(id="invoice-2", invoice_number="2", paid_at="2027-01-05T09:00:00Z")
    result = build(gron_invoice(), later, today="2027-01-10")
    assert [a["invoice_id"] for a in result["arenden"]] == ["invoice-1"]
    assert blockers(result) == [("invoice-2", "MIXED_PAYMENT_YEARS")]

  def test_stops_at_100_arenden_per_file(self) -> None:
    assert GRON_TEKNIK_MAX_ARENDEN_PER_FILE == 100
    result = build(*(gron_invoice(id=f"invoice-{i}", invoice_number=str(i)) for i in range(101)))
    assert len(result["arenden"]) == 100
    assert blockers(result) == [("invoice-100", "TOO_MANY_CASES")]

  def test_passes_on_the_blocker_of_an_invoice_the_claim_refuses_and_makes_no_file_from_nothing(self) -> None:
    result = build(gron_invoice(status="sent", paid_at=None, paid_amount=0))
    assert result["xml"] is None
    assert blockers(result) == [("invoice-1", "NOT_PAID")]

  def test_names_the_invoice_in_the_warnings_it_carries_over(self) -> None:
    [warning] = build(gron_invoice(paid_at="2025-06-01T09:00:00Z"), today="2026-02-02")["warnings"]
    assert warning.startswith("Faktura 123456: Betalningen (2025-06-01) har passerat")
