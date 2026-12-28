"""Port of src/lib/invoices/__tests__/rot-rut-file.test.ts (52): build_rot_rut_file, evaluate_invoice_for_file,
is_past_request_deadline and normalize_brf_org_nr, pure, with the same invoices and expected values. The buyer's
personnummer is encrypted with the salary module's TS behavior (the invoicing conftest installs it while it is a
stub). The 1 500-file XML parity is tests/parity/invoicing/test_parity_invoicing.py::test_rot_rut_file."""

import math
import re
from typing import Any

import pytest
from api.bookkeeping.propose_send_lines import propose_send_lines
from api.invoices.rot_rut_file import build_rot_rut_file, evaluate_invoice_for_file, is_past_request_deadline, normalize_brf_org_nr
from api.tests.fixtures.accounted_rows import make_invoice
from api.tests.parties.owner_fakes import encrypt_personnummer

# Personnummer from Skatteverket's official example files (synthetic test identities published by the agency: never
# real people).
PNR_A = "198406012388"
PNR_B = "199604102393"
ENC_A = encrypt_personnummer(PNR_A)
ENC_B = encrypt_personnummer(PNR_B)

TODAY = "2026-07-02"


def make_item(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "item-1",
    "invoice_id": "invoice-1",
    "sort_order": 0,
    "description": "Arbete",
    "quantity": 1,
    "unit": "tim",
    "unit_price": 10000,
    "line_total": 10000,
    "vat_rate": 25,
    "vat_amount": 2500,
    "deduction_type": "rot",
    "deduction_amount": 3000,
    "labor_hours": 25,
    "work_type": "BYGG",
    "housing_designation": "Stockholm Vasastan 1:23",
    "apartment_number": None,
    "brf_org_number": None,
    "created_at": "2026-06-01T00:00:00Z",
    **overrides,
  }


def make_rot_invoice(items: list[dict[str, Any]] | None = None, **overrides: Any) -> dict[str, Any]:
  return make_invoice(
    **{
      "status": "paid",
      "paid_at": "2026-06-20T10:00:00Z",
      "deduction_total": 3000,
      "deduction_personnummer_encrypted": ENC_A,
      "deduction_personnummer_last4": PNR_A[-4:],
      "items": items if items is not None else [make_item()],
      **overrides,
    }
  )


def build(type_: str, name: str, invoices: list[dict[str, Any]]) -> dict[str, Any]:
  return build_rot_rut_file(type_=type_, name=name, invoices=invoices, today=TODAY)


def blocker_code(result: dict[str, Any]) -> str:
  assert result["ok"] is False
  return result["blocker"]["code"]


class TestBuildRot:
  def test_produces_a_schema_shaped_rot_file_for_a_paid_invoice(self) -> None:
    result = build("rot", "ROT 2026-07-02", [make_rot_invoice()])
    assert result["blockers"] == []
    assert len(result["arenden"]) == 1
    assert result["requested_total"] == 3000
    assert result["file_name"] == "rot_begaran_2026-07-02.xml"
    xml = result["xml"]
    for fragment in (
      '<?xml version="1.0" encoding="UTF-8"?>',
      'xmlns:ns1="http://xmls.skatteverket.se/se/skatteverket/ht/begaran/6.0"',
      'xmlns:ns2="http://xmls.skatteverket.se/se/skatteverket/ht/komponent/begaran/6.0"',
      "<ns2:NamnPaBegaran>ROT 2026-07-02</ns2:NamnPaBegaran>",
      "<ns2:RotBegaran>",
      f"<ns2:Kopare>{PNR_A}</ns2:Kopare>",
      "<ns2:BetalningsDatum>2026-06-20</ns2:BetalningsDatum>",
      "<ns2:PrisForArbete>12500</ns2:PrisForArbete>",
      "<ns2:BetaltBelopp>9500</ns2:BetaltBelopp>",
      "<ns2:BegartBelopp>3000</ns2:BegartBelopp>",
      "<ns2:Ovrigkostnad>0</ns2:Ovrigkostnad>",
      "<ns2:Fastighetsbeteckning>Stockholm Vasastan 1:23</ns2:Fastighetsbeteckning>",
      "<ns2:Bygg>",
      "<ns2:AntalTimmar>25</ns2:AntalTimmar>",
      "<ns2:Materialkostnad>0</ns2:Materialkostnad>",
    ):
      assert fragment in xml

  def test_is_byte_identical_for_a_plain_sek_invoice(self) -> None:
    # Locks the SEK output: threading currency through the amount block must not move a single character.
    expected = "\n".join(
      [
        '<?xml version="1.0" encoding="UTF-8"?>',
        " ".join(
          [
            '<ns1:Begaran xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"',
            'xmlns:ns1="http://xmls.skatteverket.se/se/skatteverket/ht/begaran/6.0"',
            'xmlns:ns2="http://xmls.skatteverket.se/se/skatteverket/ht/komponent/begaran/6.0">',
          ]
        ),
        "\t<ns2:NamnPaBegaran>ROT 2026-07-02</ns2:NamnPaBegaran>",
        "\t<ns2:RotBegaran>",
        "\t\t<ns2:Arenden>",
        f"\t\t\t<ns2:Kopare>{PNR_A}</ns2:Kopare>",
        "\t\t\t<ns2:BetalningsDatum>2026-06-20</ns2:BetalningsDatum>",
        "\t\t\t<ns2:PrisForArbete>12500</ns2:PrisForArbete>",
        "\t\t\t<ns2:BetaltBelopp>9500</ns2:BetaltBelopp>",
        "\t\t\t<ns2:BegartBelopp>3000</ns2:BegartBelopp>",
        "\t\t\t<ns2:FakturaNr>F-2024001</ns2:FakturaNr>",
        "\t\t\t<ns2:Ovrigkostnad>0</ns2:Ovrigkostnad>",
        "\t\t\t<ns2:Fastighetsbeteckning>Stockholm Vasastan 1:23</ns2:Fastighetsbeteckning>",
        "\t\t\t<ns2:UtfortArbete>",
        "\t\t\t\t<ns2:Bygg>",
        "\t\t\t\t\t<ns2:AntalTimmar>25</ns2:AntalTimmar>",
        "\t\t\t\t\t<ns2:Materialkostnad>0</ns2:Materialkostnad>",
        "\t\t\t\t</ns2:Bygg>",
        "\t\t\t</ns2:UtfortArbete>",
        "\t\t</ns2:Arenden>",
        "\t</ns2:RotBegaran>",
        "</ns1:Begaran>",
      ]
    )
    assert build("rot", "ROT 2026-07-02", [make_rot_invoice()])["xml"] == expected

  def test_emits_arende_elements_in_the_xsd_sequence_order(self) -> None:
    xml = build("rot", "Ordning", [make_rot_invoice()])["xml"]
    order = ["Kopare", "BetalningsDatum", "PrisForArbete", "BetaltBelopp", "BegartBelopp", "FakturaNr", "Ovrigkostnad", "Fastighetsbeteckning", "UtfortArbete"]
    positions = [xml.find(f"<ns2:{el}") for el in order]
    assert all(pos > -1 for pos in positions)
    assert positions == sorted(positions)

  def test_aggregates_hours_per_work_type_and_orders_work_elements_per_xsd(self) -> None:
    items = [
      make_item(id="i1", work_type="VVS", labor_hours=3, line_total=3000, vat_amount=750, deduction_amount=900),
      make_item(id="i2", work_type="EL", labor_hours=2, line_total=2000, vat_amount=500, deduction_amount=600),
      make_item(id="i3", work_type="VVS", labor_hours=2.4, line_total=1000, vat_amount=250, deduction_amount=300),
    ]
    xml = build("rot", "Aggregering", [make_rot_invoice(items)])["xml"]
    # 3 + 2.4 h VVS -> 5 (whole hours per XSD long)
    assert re.search(r"<ns2:Vvs>\s*<ns2:AntalTimmar>5</ns2:AntalTimmar>", xml)
    assert re.search(r"<ns2:El>\s*<ns2:AntalTimmar>2</ns2:AntalTimmar>", xml)
    # El precedes Vvs in the XSD sequence
    assert xml.index("<ns2:El>") < xml.index("<ns2:Vvs>")

  def test_uses_lagenhetsnummer_and_normalized_brf_orgnr_for_bostadsratt(self) -> None:
    items = [make_item(housing_designation=None, apartment_number="1101", brf_org_number="769600-0000")]
    xml = build("rot", "Brf", [make_rot_invoice(items)])["xml"]
    assert "Fastighetsbeteckning" not in xml
    assert "<ns2:LagenhetsNr>1101</ns2:LagenhetsNr>" in xml
    assert "<ns2:BrfOrgNr>167696000000</ns2:BrfOrgNr>" in xml

  def test_escapes_xml_special_characters_and_clamps_namn_pa_begaran_to_16_chars(self) -> None:
    items = [make_item(housing_designation='Gränby 1:2 & "Södra" <3')]
    xml = build("rot", "Väldigt långt namn på begäran som klipps", [make_rot_invoice(items, invoice_number="F<&>2026")])["xml"]
    assert "Gränby 1:2 &amp; &quot;Södra&quot; &lt;3" in xml
    assert "<ns2:FakturaNr>F&lt;&amp;&gt;2026</ns2:FakturaNr>" in xml
    match = re.search(r"<ns2:NamnPaBegaran>(.*)</ns2:NamnPaBegaran>", xml)
    assert match is not None
    assert match.group(1) == "Väldigt långt na"


def make_rut_invoice(items: list[dict[str, Any]]) -> dict[str, Any]:
  return make_rot_invoice(items, deduction_personnummer_encrypted=ENC_B)


class TestBuildRut:
  def test_wraps_arenden_in_hushall_begaran_and_accepts_it_tjanster(self) -> None:
    items = [make_item(deduction_type="rut", work_type="IT", labor_hours=4, housing_designation=None, deduction_amount=5000)]
    xml = build("rut", "RUT juni", [make_rut_invoice(items)])["xml"]
    assert "<ns2:HushallBegaran>" in xml
    assert "RotBegaran" not in xml
    assert re.search(r"<ns2:ItTjanster>\s*<ns2:AntalTimmar>4</ns2:AntalTimmar>", xml)
    # No property elements for rut
    assert "Fastighetsbeteckning" not in xml

  def test_reports_schablontjanster_as_utfort_without_hours(self) -> None:
    items = [make_item(deduction_type="rut", work_type="TVATT", labor_hours=None, housing_designation=None, deduction_amount=250)]
    xml = build("rut", "Schablon", [make_rut_invoice(items)])["xml"]
    assert re.search(r"<ns2:TvattVidTvattinrattning>\s*<ns2:Utfort>true</ns2:Utfort>", xml)
    assert "AntalTimmar" not in xml


EUR_RATE = 11.4


def ledger_1513(invoice: dict[str, Any]) -> float:
  """The ledger's own 1513 debit for this invoice, per öre."""
  total = 0.0
  for line in propose_send_lines({"invoice": invoice, "entityType": "enskild_firma"}):
    if line["account_number"] == "1513":
      total += float(line["debit_amount"] or 0)
  return total


def make_eur_rot_invoice(item: dict[str, Any], **overrides: Any) -> dict[str, Any]:
  merged = make_item(**item)
  return make_rot_invoice(
    [merged],
    **{
      "currency": "EUR",
      "exchange_rate": EUR_RATE,
      "subtotal": merged["line_total"],
      "vat_amount": merged["vat_amount"],
      "total": merged["line_total"] + merged["vat_amount"],
      **overrides,
    },
  )


class TestForeignCurrencyKronorConversion:
  """Begaran.xsd has no currency attribute: every belopp is an xs:long in kronor. The ledger already converts (BAS 1513
  is debited in SEK), so the file converts with the same rate or the receivable can never clear."""

  def test_emits_sek_whole_kronor_for_a_3000_eur_rot_invoice(self) -> None:
    # 3 000 EUR arbete + 750 EUR moms = 3 750 EUR; avdrag 30 % = 1 125 EUR, rate 11,40:
    #   PrisForArbete 42 750 kr, BegartBelopp 12 825 kr, BetaltBelopp 29 925 kr
    invoice = make_eur_rot_invoice({"unit_price": 3000, "quantity": 1, "line_total": 3000, "vat_amount": 750, "deduction_amount": 1125, "labor_hours": 10})
    result = build("rot", "EUR", [invoice])
    assert result["blockers"] == []
    xml = result["xml"]
    assert "<ns2:PrisForArbete>42750</ns2:PrisForArbete>" in xml
    assert "<ns2:BegartBelopp>12825</ns2:BegartBelopp>" in xml
    assert "<ns2:BetaltBelopp>29925</ns2:BetaltBelopp>" in xml
    assert result["requested_total"] == 12825
    # The begäran and the receivable are the same claim (whole kronor, floored).
    assert result["arenden"][0]["begart_belopp"] == math.floor(ledger_1513(invoice))

  def test_asks_for_8906_kr_not_781_on_the_781_25_eur_deduction_case(self) -> None:
    invoice = make_eur_rot_invoice(
      {"unit_price": 2083.33, "quantity": 1, "line_total": 2083.33, "vat_amount": 520.83, "deduction_amount": 781.25, "labor_hours": 8}
    )
    result = build("rot", "EUR 625", [invoice])
    assert result["blockers"] == []
    xml = result["xml"]
    assert "<ns2:BegartBelopp>8906</ns2:BegartBelopp>" in xml
    assert "<ns2:BegartBelopp>781</ns2:BegartBelopp>" not in xml
    assert ledger_1513(invoice) == 8906.25
    assert result["arenden"][0]["begart_belopp"] == 8906

  def test_missing_exchange_rate_rather_than_a_guessed_figure_when_the_rate_is_absent(self) -> None:
    for rate in (None, 0, -1):
      invoice = make_eur_rot_invoice({"unit_price": 3000, "line_total": 3000, "vat_amount": 750, "deduction_amount": 900}, exchange_rate=rate)
      result = evaluate_invoice_for_file("rot", invoice)
      assert blocker_code(result) == "MISSING_EXCHANGE_RATE"
      assert "växelkurs" in result["blocker"]["message"]

  def test_refuses_to_build_a_file_from_a_rate_less_foreign_invoice(self) -> None:
    invoice = make_eur_rot_invoice({"unit_price": 3000, "line_total": 3000, "vat_amount": 750, "deduction_amount": 900}, exchange_rate=None)
    result = build("rot", "Utan kurs", [invoice])
    assert result["xml"] is None
    assert result["requested_total"] == 0
    assert [b["code"] for b in result["blockers"]] == ["MISSING_EXCHANGE_RATE"]

  def test_requested_total_sums_kronor_never_mixed_currencies(self) -> None:
    # One SEK invoice (3 000 kr avdrag) + one EUR invoice (900 EUR = 10 260 kr).
    eur = make_eur_rot_invoice({"unit_price": 3000, "quantity": 1, "line_total": 3000, "vat_amount": 750, "deduction_amount": 900, "labor_hours": 10})
    result = build("rot", "Blandad valuta", [make_rot_invoice(), eur])
    assert result["blockers"] == []
    assert [a["begart_belopp"] for a in result["arenden"]] == [3000, 10260]
    assert result["requested_total"] == 13260
    assert result["requested_total"] != 3900


def sv_amount(n: float) -> str:
  """toLocaleString('sv-SE', 2 decimals): NBSP thousands separators, decimal comma."""
  return f"{n:,.2f}".replace(",", " ").replace(".", ",")


class TestEligibilityBlockers:
  def test_not_paid_for_unpaid_invoices(self) -> None:
    assert blocker_code(evaluate_invoice_for_file("rot", make_rot_invoice(status="sent"))) == "NOT_PAID"

  def test_missing_payment_date_when_paid_without_paid_at(self) -> None:
    assert blocker_code(evaluate_invoice_for_file("rot", make_rot_invoice(paid_at=None))) == "MISSING_PAYMENT_DATE"

  def test_future_payment_date_when_the_recorded_payment_is_after_today(self) -> None:
    assert blocker_code(evaluate_invoice_for_file("rot", make_rot_invoice(paid_at="2026-07-03T10:00:00Z"), TODAY)) == "FUTURE_PAYMENT_DATE"

  def test_no_deduction_of_type_when_the_invoice_has_no_lines_of_the_requested_type(self) -> None:
    assert blocker_code(evaluate_invoice_for_file("rut", make_rot_invoice())) == "NO_DEDUCTION_OF_TYPE"

  def test_no_deduction_of_type_points_at_the_other_type_when_the_deduction_is_the_other_kind(self) -> None:
    # A rot invoice evaluated as rut must say "this is ROT", not just "no rut lines" (#1884).
    result = evaluate_invoice_for_file("rut", make_rot_invoice())
    assert result["ok"] is False
    assert "ROT" in result["blocker"]["message"]
    assert "hanteras under ROT" in result["blocker"]["message"]

  def test_no_deduction_of_type_keeps_the_plain_message_when_no_deduction_lines_exist_at_all(self) -> None:
    result = evaluate_invoice_for_file("rot", make_rot_invoice([make_item(deduction_type=None, work_type=None, deduction_amount=0)]))
    assert blocker_code(result) == "NO_DEDUCTION_OF_TYPE"
    assert result["blocker"]["message"] == "Fakturan har inga ROT-rader."

  def test_deduction_total_missing_when_lines_carry_a_deduction_the_header_never_recorded(self) -> None:
    # Older imports left deduction_total NULL/0 despite deduction lines.
    without_header = make_rot_invoice()
    del without_header["deduction_total"]
    for invoice in (make_rot_invoice(deduction_total=0), without_header):
      assert blocker_code(evaluate_invoice_for_file("rot", invoice)) == "DEDUCTION_TOTAL_MISSING"

  def test_deduction_total_missing_wins_over_not_paid(self) -> None:
    invoice = make_rot_invoice(deduction_total=0, status="partially_paid", remaining_amount=3000)
    assert blocker_code(evaluate_invoice_for_file("rot", invoice)) == "DEDUCTION_TOTAL_MISSING"

  def test_accepts_partially_paid_when_the_customer_share_is_settled(self) -> None:
    # Customer share = total - deduction_total = 9 500; paid_amount covers it though the status never flipped to paid.
    result = evaluate_invoice_for_file("rot", make_rot_invoice(status="partially_paid", remaining_amount=0, paid_amount=9500))
    assert result["ok"] is True
    assert (result["value"]["arende"]["begart_belopp"], result["value"]["arende"]["betalnings_datum"]) == (3000, "2026-06-20")

  def test_derives_the_customer_share_from_header_fields_not_the_stored_remaining_amount(self) -> None:
    # payment-sync's storno path recomputes remaining_amount WITHOUT subtracting deduction_total: the gate keys on
    # total - paid_amount - deduction_total = 0 and accepts anyway.
    result = evaluate_invoice_for_file("rot", make_rot_invoice(status="partially_paid", remaining_amount=3000, paid_amount=9500))
    assert result["ok"] is True

  def test_not_paid_with_the_outstanding_amount_for_a_genuinely_partial_payment(self) -> None:
    result = evaluate_invoice_for_file("rot", make_rot_invoice(status="partially_paid", remaining_amount=4500, paid_amount=5000))
    assert blocker_code(result) == "NOT_PAID"
    assert "delbetald" in result["blocker"]["message"]
    assert f"{sv_amount(4500)} kr" in result["blocker"]["message"]

  def test_reports_the_true_customer_share_even_when_remaining_amount_is_corrupted(self) -> None:
    # Stored remaining says 7 500, but the customer share outstanding is 12 500 - 5 000 - 3 000 = 4 500.
    result = evaluate_invoice_for_file("rot", make_rot_invoice(status="partially_paid", remaining_amount=7500, paid_amount=5000))
    assert blocker_code(result) == "NOT_PAID"
    assert sv_amount(4500) in result["blocker"]["message"]
    assert sv_amount(7500) not in result["blocker"]["message"]

  def test_missing_payment_date_for_a_settled_partially_paid_invoice_without_paid_at(self) -> None:
    invoice = make_rot_invoice(status="partially_paid", remaining_amount=0, paid_amount=9500, paid_at=None)
    assert blocker_code(evaluate_invoice_for_file("rot", invoice)) == "MISSING_PAYMENT_DATE"

  def test_mixed_deduction_types_when_rot_and_rut_lines_share_an_invoice(self) -> None:
    items = [make_item(), make_item(id="i2", deduction_type="rut", work_type="STAD", labor_hours=2)]
    assert blocker_code(evaluate_invoice_for_file("rot", make_rot_invoice(items))) == "MIXED_DEDUCTION_TYPES"

  def test_missing_personnummer_without_an_encrypted_personnummer(self) -> None:
    assert blocker_code(evaluate_invoice_for_file("rot", make_rot_invoice(deduction_personnummer_encrypted=None))) == "MISSING_PERSONNUMMER"

  def test_personnummer_unreadable_on_undecryptable_ciphertext(self) -> None:
    assert blocker_code(evaluate_invoice_for_file("rot", make_rot_invoice(deduction_personnummer_encrypted="deadbeef"))) == "PERSONNUMMER_UNREADABLE"

  def test_missing_work_type_when_a_deduction_line_has_no_arbetstyp(self) -> None:
    assert blocker_code(evaluate_invoice_for_file("rot", make_rot_invoice([make_item(work_type=None)]))) == "MISSING_WORK_TYPE"

  def test_invalid_work_type_for_it_flagged_as_rot(self) -> None:
    assert blocker_code(evaluate_invoice_for_file("rot", make_rot_invoice([make_item(work_type="IT")]))) == "INVALID_WORK_TYPE"

  def test_missing_hours_when_a_non_schablon_line_lacks_labor_hours(self) -> None:
    assert blocker_code(evaluate_invoice_for_file("rot", make_rot_invoice([make_item(labor_hours=None)]))) == "MISSING_HOURS"

  def test_hours_out_of_range_above_999_hours(self) -> None:
    assert blocker_code(evaluate_invoice_for_file("rot", make_rot_invoice([make_item(labor_hours=1200)]))) == "HOURS_OUT_OF_RANGE"

  def test_missing_property_when_a_rot_invoice_has_no_property_info(self) -> None:
    assert blocker_code(evaluate_invoice_for_file("rot", make_rot_invoice([make_item(housing_designation=None)]))) == "MISSING_PROPERTY"

  def test_invalid_brf_orgnr_on_a_malformed_brf_orgnr(self) -> None:
    items = [make_item(housing_designation=None, apartment_number="1101", brf_org_number="123")]
    assert blocker_code(evaluate_invoice_for_file("rot", make_rot_invoice(items))) == "INVALID_BRF_ORGNR"

  def test_price_below_minimum_when_arbetskostnaden_rounds_below_2_kr(self) -> None:
    items = [make_item(line_total=1, vat_amount=0, deduction_amount=0.3, labor_hours=1)]
    assert blocker_code(evaluate_invoice_for_file("rot", make_rot_invoice(items))) == "PRICE_BELOW_MINIMUM"

  def test_zero_deduction_when_the_deduction_rounds_to_0_kr(self) -> None:
    items = [make_item(line_total=100, vat_amount=25, deduction_amount=0, labor_hours=1)]
    assert blocker_code(evaluate_invoice_for_file("rot", make_rot_invoice(items))) == "ZERO_DEDUCTION"

  def test_deduction_exceeds_payment_when_begart_belopp_exceeds_what_the_buyer_paid(self) -> None:
    # 100 kr work, 60 kr deduction -> buyer paid 40 kr < 60 kr requested.
    items = [make_item(line_total=80, vat_amount=20, deduction_amount=60, labor_hours=1)]
    assert blocker_code(evaluate_invoice_for_file("rot", make_rot_invoice(items))) == "DEDUCTION_EXCEEDS_PAYMENT"

  def test_allows_begart_belopp_equal_to_betalt_belopp(self) -> None:
    items = [make_item(deduction_type="rut", work_type="STAD", line_total=80, vat_amount=20, deduction_amount=50, labor_hours=2, housing_designation=None)]
    assert evaluate_invoice_for_file("rut", make_rot_invoice(items))["ok"] is True

  def test_floors_a_half_krona_deduction_instead_of_manufacturing_begart_over_betalt(self) -> None:
    # 100 kr work + 25 kr moms = 125 kr; rut 50 % = 62,50 kr: the begäran asks for 62 (floor), not 63.
    invoice = make_rot_invoice(
      [make_item(deduction_type="rut", work_type="STAD", line_total=100, vat_amount=25, deduction_amount=62.5, labor_hours=1, housing_designation=None)]
    )
    evaluated = evaluate_invoice_for_file("rut", invoice)
    assert evaluated["ok"] is True
    arende = evaluated["value"]["arende"]
    assert (arende["pris_for_arbete"], arende["begart_belopp"], arende["betalt_belopp"]) == (125, 62, 62)
    xml = build("rut", "Halvkrona", [invoice])["xml"]
    assert "<ns2:PrisForArbete>125</ns2:PrisForArbete>" in xml
    assert "<ns2:BetaltBelopp>62</ns2:BetaltBelopp>" in xml
    assert "<ns2:BegartBelopp>62</ns2:BegartBelopp>" in xml

  def test_floors_a_rot_half_ore_deduction_that_the_old_rounding_pushed_past_the_30_percent_cap(self) -> None:
    # 500 kr labor + 125 moms = 625 kr; ROT 30 % = 187,50: the floor emits 187/437.
    result = evaluate_invoice_for_file("rot", make_rot_invoice([make_item(line_total=500, vat_amount=125, deduction_amount=187.5, labor_hours=5)]))
    assert result["ok"] is True
    arende = result["value"]["arende"]
    assert (arende["pris_for_arbete"], arende["begart_belopp"], arende["betalt_belopp"]) == (625, 187, 437)

  def test_drops_the_ore_from_pris_for_arbete_and_betalt_belopp_instead_of_rounding_them_up(self) -> None:
    # "Uppgifter om belopp ska anges i hela krontal så att öretal faller bort" (lag 2009:194, 5 §). 802,80 kr labor +
    # 200,70 moms = 1 003,50 kr; the invoice credits ROT 301 kr, so the buyer paid 702,50 kr: 1 003 and 702.
    invoice = make_rot_invoice([make_item(line_total=802.8, vat_amount=200.7, deduction_amount=301, labor_hours=5)], deduction_total=301)
    result = evaluate_invoice_for_file("rot", invoice)
    assert result["ok"] is True
    arende = result["value"]["arende"]
    assert (arende["pris_for_arbete"], arende["betalt_belopp"], arende["begart_belopp"]) == (1003, 702, 301)
    xml = build("rot", "Halv krona", [invoice])["xml"]
    assert "<ns2:PrisForArbete>1003</ns2:PrisForArbete>" in xml
    assert "<ns2:BetaltBelopp>702</ns2:BetaltBelopp>" in xml

  def test_states_betalt_belopp_as_what_the_buyer_paid_ore_dropped_when_the_credit_carries_ore(self) -> None:
    # A foreign invoice keeps öre on its SEK credit: 125 EUR at 10,0264 = 1 253,30 kr, credit 37,50 EUR = 375,99 kr, so
    # the buyer paid 877,31 kr. Subtracting the truncated begärt from the price would state 878, a krona never paid.
    invoice = make_eur_rot_invoice(
      {"unit_price": 100, "line_total": 100, "vat_amount": 25, "deduction_amount": 37.5, "labor_hours": 2}, exchange_rate=10.0264, deduction_total=37.5
    )
    result = evaluate_invoice_for_file("rot", invoice)
    assert result["ok"] is True
    arende = result["value"]["arende"]
    assert (arende["pris_for_arbete"], arende["begart_belopp"], arende["betalt_belopp"]) == (1253, 375, 877)

  def test_ore_rounds_the_deduction_sum_before_flooring_so_float_noise_cannot_drop_a_krona(self) -> None:
    common = {"deduction_type": "rut", "work_type": "STAD", "labor_hours": 1, "housing_designation": None}
    items = [
      make_item(id="i1", line_total=33.6, vat_amount=8.4, deduction_amount=21.0, **common),
      make_item(id="i2", line_total=33.6, vat_amount=8.4, deduction_amount=20.99, **common),
      make_item(id="i3", line_total=33.62, vat_amount=8.41, deduction_amount=21.01, **common),
    ]
    result = evaluate_invoice_for_file("rut", make_rot_invoice(items))
    assert result["ok"] is True
    assert result["value"]["arende"]["begart_belopp"] == 63

  def test_collects_blockers_per_invoice_while_still_emitting_eligible_ones(self) -> None:
    result = build("rot", "Blandat", [make_rot_invoice(), make_rot_invoice(status="sent", invoice_number="F-BAD")])
    assert len(result["arenden"]) == 1
    assert [b["invoice_number"] for b in result["blockers"]] == ["F-BAD"]
    assert result["xml"] is not None

  def test_mixed_payment_years_when_one_file_spans_more_than_one_payment_year(self) -> None:
    result = build(
      "rot",
      "Två år",
      [
        make_rot_invoice(id="invoice-2026", invoice_number="F-2026"),
        make_rot_invoice(id="invoice-2025", invoice_number="F-2025", paid_at="2025-12-30T10:00:00Z"),
      ],
    )
    assert len(result["arenden"]) == 1
    assert [(b["invoice_id"], b["code"]) for b in result["blockers"]] == [("invoice-2025", "MIXED_PAYMENT_YEARS")]

  def test_too_many_cases_when_a_file_contains_more_than_100_cases(self) -> None:
    base = make_rot_invoice()
    invoices = [{**base, "id": f"invoice-{i + 1}", "invoice_number": f"F-{i + 1}"} for i in range(101)]
    result = build("rot", "För många", invoices)
    assert len(result["arenden"]) == 100
    assert [(b["invoice_id"], b["code"]) for b in result["blockers"]] == [("invoice-101", "TOO_MANY_CASES")]

  def test_returns_xml_none_when_nothing_is_eligible(self) -> None:
    result = build("rot", "Tomt", [make_rot_invoice(status="sent")])
    assert result["xml"] is None
    assert result["requested_total"] == 0


class TestDeadlineAndHelpers:
  def test_warns_when_the_31_january_deadline_has_passed(self) -> None:
    result = build("rot", "Sen", [make_rot_invoice(paid_at="2024-12-30T00:00:00Z")])
    assert len(result["warnings"]) == 1
    assert "31 januari" in result["warnings"][0]

  def test_is_past_request_deadline_boundary_behavior(self) -> None:
    assert is_past_request_deadline("2025-06-01", "2026-01-31") is False
    assert is_past_request_deadline("2025-06-01", "2026-02-01") is True
    assert is_past_request_deadline("2026-01-15", "2026-07-02") is False

  def test_normalize_brf_org_nr_handles_10_12_digits_and_rejects_the_rest(self) -> None:
    assert normalize_brf_org_nr("769600-0000") == "167696000000"
    assert normalize_brf_org_nr("167696000000") == "167696000000"
    assert normalize_brf_org_nr("76960") is None
    # 12 digits without the sekelsiffra 16 prefix is not a valid orgnr.
    assert normalize_brf_org_nr("123456789012") is None

  def test_matches_the_shape_of_skatteverkets_official_rot_example(self) -> None:
    # Mirror exempel_rot_3st.xml ärende 2: fastighet + one work type.
    items = [make_item(work_type="GLAS_PLAT", labor_hours=4, housing_designation="TEST 1:7", line_total=1600, vat_amount=400, deduction_amount=600)]
    xml = build("rot", "Exempel Rot", [make_rot_invoice(items)])["xml"]
    arende = r"\s*".join(
      [
        r"<ns2:Arenden>",
        r"<ns2:Kopare>\d{12}</ns2:Kopare>",
        r"<ns2:BetalningsDatum>\d{4}-\d{2}-\d{2}</ns2:BetalningsDatum>",
        r"<ns2:PrisForArbete>2000</ns2:PrisForArbete>",
        r"<ns2:BetaltBelopp>1400</ns2:BetaltBelopp>",
        r"<ns2:BegartBelopp>600</ns2:BegartBelopp>",
      ]
    )
    assert re.search(arende, xml)
    assert re.search(r"<ns2:Fastighetsbeteckning>TEST 1:7</ns2:Fastighetsbeteckning>\s*<ns2:UtfortArbete>\s*<ns2:GlasPlatarbete>", xml)


class TestReclaimedDeduction:
  def test_deduction_reclaimed_blocks_an_invoice_whose_refused_share_was_booked_onto_the_customer(self) -> None:
    assert blocker_code(evaluate_invoice_for_file("rot", make_rot_invoice(deduction_reclaimed_total=1000))) == "DEDUCTION_RECLAIMED"

  @pytest.mark.parametrize("invoice", [make_rot_invoice(deduction_reclaimed_total=0), make_rot_invoice()])
  def test_a_zero_or_absent_reclaimed_total_changes_nothing(self, invoice: dict[str, Any]) -> None:
    assert evaluate_invoice_for_file("rot", invoice)["ok"] is True
