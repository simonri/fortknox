"""Port of src/lib/reconciliation/__tests__/bank-logos.test.ts (3 cases)."""

from pathlib import Path

from api.reconciliation.bank_logos import BANK_LOGO_SLUGS, bank_logo_url

WEB_PUBLIC = Path(__file__).resolve().parents[6] / "apps" / "web" / "public"


class TestBankLogoUrl:
  def test_maps_every_prod_bank_name_to_an_icon(self) -> None:
    cases = [
      ("SEB", "seb"),
      ("Lunar", "lunar"),
      ("Handelsbanken", "handelsbanken"),
      ("Swedbank", "swedbank"),
      ("Nordea", "nordea"),
      ("Nordea Corporate", "nordea"),
      ("Svea Bank", "svea"),
      ("Länsförsäkringar Bank", "lansforsakringar"),
      ("Revolut", "revolut"),
      ("Wise", "wise"),
      ("Danske Bank", "danske"),
      ("Klarna", "klarna"),
      ("Northmill", "northmill"),
      ("PayPal", "paypal"),
    ]
    for name, slug in cases:
      assert bank_logo_url(name) == f"/logos/banks/{slug}.png", name

  def test_falls_back_through_candidates_avoids_substring_false_positives_and_returns_none_for_unknowns(self) -> None:
    assert bank_logo_url(None, None, "Swedbank Företagskonto") == "/logos/banks/swedbank.png"
    # "seb"/"wise" only match as words: no logo hijacking from lookalikes.
    assert bank_logo_url("Riseberga Sparbank") is None
    assert bank_logo_url("Otherwise AB") is None
    assert bank_logo_url("Sparbanken Sjuhärad") is None
    assert bank_logo_url("Mock ASPSP") is None
    assert bank_logo_url() is None

  def test_every_mapped_icon_file_exists_in_public_logos_banks(self) -> None:
    files = {p.name for p in (WEB_PUBLIC / "logos" / "banks").iterdir()}
    slugs = [
      "handelsbanken",
      "swedbank",
      "seb",
      "nordea",
      "lunar",
      "svea",
      "lansforsakringar",
      "revolut",
      "wise",
      "danske",
      "klarna",
      "northmill",
      "paypal",
      "stripe",
    ]
    assert list(BANK_LOGO_SLUGS) == slugs
    for slug in slugs:
      assert f"{slug}.png" in files, slug
