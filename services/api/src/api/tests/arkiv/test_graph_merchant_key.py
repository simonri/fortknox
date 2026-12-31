"""Port of src/lib/arkiv/graph/__tests__/merchant-key.test.ts."""

import pytest
from api.arkiv.graph.merchant_key import is_payment_text, merchant_key, merchant_label


class TestMerchantKey:
  @pytest.mark.parametrize(
    ("raw", "key"),
    [
      ("ALMI FÖRETAG Autogiro", "almi företag"),
      ("ALMI FÖRETAG", "almi företag"),
      ("MR Cake Stockholm K3667 Kortköp", "mr cake stockholm"),
      ("WISPR           K3667 Kortköp/", "wispr"),
      ("BOLAGSVERKET    K3667 Kortköp/", "bolagsverket"),
      ("ANTHROPIC* CLAUDE SUB SAN FRANCISCO", "anthropic"),
    ],
  )
  def test_makes_one_key_of_the_ways_a_bank_spells_a_counterparty(self, raw: str, key: str) -> None:
    assert merchant_key(raw) == key

  @pytest.mark.parametrize(
    ("raw", "key"),
    [("Higgsfield Inc.", "higgsfield"), ("Apple Retail Sweden AB", "apple retail sweden"), ("Framer B.V.", "framer"), ("Anthropic, PBC", "anthropic")],
  )
  def test_drops_legal_suffixes_so_a_party_name_and_the_bank_text_meet(self, raw: str, key: str) -> None:
    assert merchant_key(raw) == key

  @pytest.mark.parametrize(("raw", "key"), [("1260424603197 Pris betalning", ""), ("1511768101", ""), (None, ""), ("SKATTEVERKET", "skatteverket")])
  def test_leaves_nothing_for_a_bare_reference_and_keeps_a_real_name(self, raw: str | None, key: str) -> None:
    assert merchant_key(raw) == key

  @pytest.mark.parametrize(
    ("raw", "label"),
    [("ALMI FÖRETAG Autogiro", "Almi Företag"), ("MR Cake Stockholm K3667 Kortköp", "MR Cake Stockholm"), ("WISPR           K3667 Kortköp/", "Wispr")],
  )
  def test_labels_the_node_from_the_key(self, raw: str, label: str) -> None:
    assert merchant_label(raw) == label


class TestIsPaymentText:
  @pytest.mark.parametrize(
    "raw", ["LÖN Juli Emil Överföring VIA Internet", "Utbetalning", "Eget uttag", "Överföring 1234 56 789", "Inbetalning AV Aktiekapital"]
  )
  def test_knows_a_salary_transfer_the_banks_own_utbetalning_and_an_own_withdrawal_name_no_payee(self, raw: str) -> None:
    assert is_payment_text(merchant_key(raw))

  @pytest.mark.parametrize("raw", ["Konsult", "ALMI FÖRETAG Autogiro", "SKATTEVERKET", ""])
  def test_keeps_a_real_payee_however_vague(self, raw: str) -> None:
    assert not is_payment_text(merchant_key(raw))
