"""Ports of src/lib/parties/__tests__/ledger-key.test.ts (24 cases: the 19 `it.each` rows, 3 more ledgerKey cases and
the 2 displayNameFromVoucherText cases) and name-extract.test.ts (9 cases), the lib tests of ledger-key.ts and
name-extract.ts, ported early by parties.api.01."""

import pytest
from api.parties.ledger_key import display_name_from_voucher_text, ledger_key
from api.parties.name_extract import NameCandidate, extract_name_candidates, extract_vat_numbers

# Shared with the get_observed_parties cases (test_observed_parties_pg.py), as Accounted shared them with
# tests/pg/observed-parties-rpc.pg.test.ts.
LEDGER_KEY_CASES: list[tuple[str, str]] = [
  ("Utlägg Anthropic · Anthropic PBC, 206,12 EUR inkl. 41,22 EUR VAT-Sweden 25% via OSS.", "utlägg anthropic"),
  ("1511768101 · Visma Spcs AB, faktura 2025-10-02, programvarulicens/abonnemang", "visma spcs"),
  ("TIC identity     BG 0000005786439 Bg-bet. via internet · Faktura 20250746, The Intelligence Company AB (publ).", "tic identity"),
  ("Hotel at Booking.com K3667 Kortköp/uttag · Hotell, svenskt boende, 12% moms", "hotel at bookingcom"),
  ("Utlägg · Utlägg, mjukvara, leverantör ej angiven", "utlägg"),
  ("1260424603197 Pris betalning", "pris betalning"),
  ("leverantörsfaktura 20250928, The Intelligence Company AB (publ)", "the intelligence company publ"),
  ("Levfakt BEIJER BYGGMATERIAL AB (2089)", "beijer byggmaterial"),
  ("Levfakt Beijer Byggmaterial AB, 097 (1001)", "beijer byggmaterial"),
  ("Leverantörsfaktura från 18 Loopia, 1009146000", "loopia"),
  ("Levfakt Exempelgross Sverige AB (178)", "exempelgross sverige"),
  ("Levfkt 1555 Telge Energi", "telge energi"),
  ("Levbet. MiSUMi (2189107)", "misumi"),
  ("Kvitto OpenAI", "openai"),
  ("Inköp av varor", "inköp av varor"),
  ("Bankkostnad", "bankkostnad"),
  ("Google Workspace - 2025-09", "google workspace"),
  ("Telia Sverige AB", "telia sverige"),
  ("", ""),
]


class TestLedgerKey:
  @pytest.mark.parametrize(("raw", "expected"), LEDGER_KEY_CASES)
  def test_case(self, raw: str, expected: str) -> None:
    assert ledger_key(raw) == expected

  def test_never_strips_inkop_which_would_turn_a_category_into_a_vendor(self) -> None:
    assert ledger_key("Inköp varor material") == "inköp varor material"

  def test_falls_back_to_the_normalised_key_when_stripping_would_leave_nothing(self) -> None:
    assert ledger_key("Faktura 12") != ""

  def test_merges_the_two_ap_spellings_of_one_supplier_onto_one_key(self) -> None:
    assert ledger_key("Levfakt BEIJER BYGGMATERIAL AB (2089)") == ledger_key("Levfakt Beijer Byggmaterial AB, 097 (1001)")


class TestDisplayNameFromVoucherText:
  def test_keeps_the_counterpart_drops_the_note_method_tokens_and_references(self) -> None:
    assert display_name_from_voucher_text("Utlägg Anthropic · Anthropic PBC, 206,12 EUR inkl. VAT") == "Utlägg Anthropic"
    assert display_name_from_voucher_text("1511768101 · Visma Spcs AB, faktura 2025-10-02") == "Visma Spcs AB"
    assert display_name_from_voucher_text("TIC identity     BG 0000005786439 Bg-bet. via internet · Faktura 20250746") == "TIC identity"
    assert display_name_from_voucher_text("Hotel at Booking.com K3667 Kortköp/uttag · Hotell") == "Hotel at Booking.com"
    assert display_name_from_voucher_text("leverantörsfaktura 20250928, The Intelligence Company AB (publ)") == "The Intelligence Company AB (publ)"
    assert display_name_from_voucher_text("1260424603197 Pris betalning") == "Pris betalning"

  def test_keeps_the_company_drops_when_and_who(self) -> None:
    assert display_name_from_voucher_text("KjellCo Oktober") == "KjellCo"
    assert display_name_from_voucher_text("Kontorsplatser j") == "Kontorsplatser"
    assert display_name_from_voucher_text("Resend Jul Överföring via internet") == "Resend"
    assert display_name_from_voucher_text("Supabase JW Maj") == "Supabase"
    assert display_name_from_voucher_text("Visma Spcs AB") == "Visma Spcs AB"
    assert display_name_from_voucher_text("Oktoberfest AB") == "Oktoberfest AB"
    assert display_name_from_voucher_text("Juli") == "Juli"


def matches(candidate: NameCandidate, expected: dict[str, object]) -> bool:
  """toMatchObject: every expected key is on the candidate with that value."""
  got = candidate.to_dict()
  return all(k in got and got[k] == v for k, v in expected.items())


class TestExtractNameCandidates:
  def test_reads_a_swedish_legal_person_out_of_an_assistant_written_description(self) -> None:
    c = extract_name_candidates("1511768101 · Visma Spcs AB, faktura 2025-10-02, programvarulicens/abonnemang")
    assert matches(c[0], {"name": "Visma Spcs AB", "legalForm": "AB", "foreign": False, "source": "legal_form"})

  def test_finds_the_company_after_a_bank_memo_head_and_keeps_publ(self) -> None:
    c = extract_name_candidates(
      "TIC identity     BG 0000005786439 Bg-bet. via internet · Faktura 20250746, The Intelligence Company AB (publ). TIC Identity-abonnemang."
    )
    assert matches(c[0], {"name": "The Intelligence Company AB (publ)", "legalForm": "AB (publ)", "foreign": False})
    assert "TIC identity" in [x.name for x in c]

  def test_marks_foreign_legal_forms_with_their_country_and_does_not_offer_them_to_scb(self) -> None:
    assert matches(
      extract_name_candidates(
        "Utlägg Framer · Framer B.V. (NL), webbdesignverktyg. Säljaren debiterat svensk moms via OSS (NL VAT NL853695386B01 på fakturan)."
      )[0],
      {"name": "Framer B.V.", "legalForm": "B.V.", "country": "NL", "foreign": True},
    )
    assert matches(
      extract_name_candidates("Polar website software Överföring via internet · Polar Software Inc. (USA) - utländsk moms 24,75 USD ej avdragsgill")[0],
      {"name": "Polar Software Inc.", "country": "US", "foreign": True},
    )
    assert matches(
      extract_name_candidates("Hostinger utlägg · Hostinger International Ltd (CY). Faktura 17,49 USD inkl 3,50 USD cypriotisk/EU-moms.")[0],
      {"name": "Hostinger International Ltd", "legalForm": "Ltd", "country": "CY", "foreign": True},
    )
    assert matches(
      extract_name_candidates("Utlägg Anthropic · Anthropic PBC, 206,12 EUR inkl. 41,22 EUR VAT-Sweden 25% via OSS.")[0],
      {"name": "Anthropic PBC", "country": "US", "foreign": True},
    )

  def test_anchors_on_a_country_word_when_there_is_no_legal_form_and_marks_the_head_foreign_too(self) -> None:
    c = extract_name_candidates(
      "Claude Maj H Överföring via internet · Anthropic Ireland, faktura 22,5 EUR inkl 4,5 EUR VAT-Sweden 25% via OSS. Säljardebiterad moms ej avdragsgill."
    )
    assert matches(c[0], {"name": "Anthropic Ireland", "country": "IE", "foreign": True, "source": "country"})
    assert matches(c[1], {"name": "Claude", "country": "IE", "foreign": True, "source": "head"})

  def test_drops_lead_words_and_counters_before_the_name(self) -> None:
    assert matches(extract_name_candidates("Delbetalning till 2 Fortnox Aktiebolag, faktura 4711")[0], {"name": "Fortnox AB", "foreign": False})
    assert matches(extract_name_candidates("Kundbet Acme Konsult AB")[0], {"name": "Acme Konsult AB", "foreign": False})
    assert matches(
      extract_name_candidates("Rättelse: Leverantörsfaktura 18299, Nordljus Advokatbyrå AB (ankomst 2)")[0],
      {"name": "Nordljus Advokatbyrå AB", "foreign": False},
    )
    assert matches(
      extract_name_candidates("Rättelse: Google oktober · Google Cloud EMEA Limited (Irland, EU). Faktura 2025-09-30")[0],
      {"name": "Google Cloud EMEA Ltd", "country": "IE", "foreign": True},
    )

  def test_keeps_a_swedish_company_swedish_even_when_the_text_mentions_vat_sweden(self) -> None:
    c = extract_name_candidates("Telia Sverige AB, faktura, VAT-Sweden 25%")
    assert matches(c[0], {"name": "Telia Sverige AB", "country": "SE", "foreign": False})

  def test_falls_back_to_the_cleaned_head_for_plain_bank_text(self) -> None:
    assert [x.to_dict() for x in extract_name_candidates("BEIJER BYGGMATERIAL 2089")] == [{"name": "BEIJER BYGGMATERIAL", "foreign": False, "source": "head"}]

  def test_does_not_mistake_uppercase_words_or_sl_for_legal_forms(self) -> None:
    assert not any(c.source == "legal_form" for c in extract_name_candidates("SL biljett Stockholm"))
    assert not any(c.source == "legal_form" for c in extract_name_candidates("DELBETALNING KONTOR"))


class TestExtractVatNumbers:
  def test_reads_eu_vat_numbers_and_ignores_uppercase_words(self) -> None:
    assert [(v.vat, v.country) for v in extract_vat_numbers("NL VAT NL853695386B01 på fakturan; rekommendera SE559538621901 hos leverantören")] == [
      ("NL853695386B01", "NL"),
      ("SE559538621901", "SE"),
    ]
    assert extract_vat_numbers("DELBETALNING SEKRETESS") == []
