"""src/lib/vat/__tests__/account-vat-box.test.ts: the per-account momsruta of 26xx VAT accounts: which accounts may carry one,
how an override projects into the declaration's dynamic mapping, and the name-based deviation hint the account dialog shows. The
motivating chart (an agent evaluation brief 2026-09-16, F1) books EU-förvärv on 2615, import on 2616 and tjänster utanför EU on
2617."""

from api.vat.account_vat_box import (
  ACCOUNT_VAT_BOX_CODES,
  ACCOUNT_VAT_BOXES,
  bas_vat_box,
  is_account_vat_box,
  is_vat_box_account,
  suggest_vat_box_from_name,
  vat_box_deviation_from_name,
  vat_box_label,
  vat_box_ruta_mapping,
)


class TestIsVatBoxAccount:
  def test_accepts_26xx_vat_accounts_and_refuses_2650_and_everything_else(self) -> None:
    assert [a for a in ("2615", "2617", "2641", "2650", "2610", "1650", "4545", "26150", "261") if is_vat_box_account(a)] == ["2615", "2617", "2641", "2610"]


class TestIsAccountVatBox:
  def test_accepts_exactly_the_stored_set(self) -> None:
    assert all(is_account_vat_box(box) for box in ACCOUNT_VAT_BOXES)
    assert not any(is_account_vat_box(value) for value in ("49", "none", "50", "05", 10, None))

  def test_keeps_ruta_49_and_the_basis_boxes_out_of_the_codes(self) -> None:
    assert list(ACCOUNT_VAT_BOX_CODES) == ["10", "11", "12", "30", "31", "32", "60", "61", "62", "48"]


class TestVatBoxRutaMapping:
  def test_routes_output_boxes_by_credit_balance_and_ruta_48_by_debit_balance(self) -> None:
    assert vat_box_ruta_mapping("30") == {"box": "ruta30", "side": "credit"}
    assert vat_box_ruta_mapping("60") == {"box": "ruta60", "side": "credit"}
    assert vat_box_ruta_mapping("10") == {"box": "ruta10", "side": "credit"}
    assert vat_box_ruta_mapping("48") == {"box": "ruta48", "side": "debit"}


class TestBasVatBox:
  def test_reads_the_bas_box_for_known_numbers_and_none_for_unknown_ones(self) -> None:
    accounts = ("2615", "2616", "2614", "2641", "2617", "2650")
    assert [bas_vat_box(a) for a in accounts] == ["60", "10", "30", "48", None, None]


class TestSuggestVatBoxFromName:
  def test_reads_the_fortnox_layout_from_the_account_names(self) -> None:
    assert suggest_vat_box_from_name("Utgående moms varuförvärv EU 25 %") == "30"
    assert suggest_vat_box_from_name("Utgående moms import av varor 25 %") == "60"
    assert suggest_vat_box_from_name("Utgående moms tjänster utanför EU 25 %") == "30"

  def test_reads_the_rate_into_the_box(self) -> None:
    assert suggest_vat_box_from_name("Utgående moms import 12 %") == "61"
    assert suggest_vat_box_from_name("Utgående moms omvänd skattskyldighet 6 %") == "32"
    assert suggest_vat_box_from_name("Utgående moms 12 %") == "11"

  def test_reads_ingaende_moms_as_ruta_48_and_plain_utgaende_as_ruta_10(self) -> None:
    assert suggest_vat_box_from_name("Ingående moms") == "48"
    assert suggest_vat_box_from_name("Beräknad ingående moms på förvärv från utlandet") == "48"
    assert suggest_vat_box_from_name("Utgående moms 25 %") == "10"

  def test_says_nothing_for_names_without_moms_or_without_a_direction(self) -> None:
    assert [suggest_vat_box_from_name(name) for name in ("Momsredovisning", "Särskilda punktskatter", "")] == [None] * 3


class TestVatBoxDeviationFromName:
  def test_flags_the_three_fortnox_accounts_that_deviate_from_bas(self) -> None:
    assert vat_box_deviation_from_name("2615", "Utgående moms varuförvärv EU 25 %") == "30"
    assert vat_box_deviation_from_name("2616", "Utgående moms import av varor 25 %") == "60"
    assert vat_box_deviation_from_name("2617", "Utgående moms tjänster utanför EU 25 %") == "30"

  def test_stays_silent_when_name_and_bas_number_agree_or_the_account_cannot_carry_a_box(self) -> None:
    assert vat_box_deviation_from_name("2615", "Utgående moms import 25 %") is None
    assert vat_box_deviation_from_name("2614", "Utgående moms omvänd skattskyldighet 25 %") is None
    assert vat_box_deviation_from_name("2641", "Debiterad ingående moms") is None
    assert vat_box_deviation_from_name("2650", "Utgående moms import") is None
    assert vat_box_deviation_from_name("4545", "Import av varor 25 %") is None


class TestVatBoxLabel:
  def test_uses_the_declaration_labels(self) -> None:
    assert vat_box_label("30") == "Utgående moms på inköp 25%"
    assert vat_box_label("48") == "Ingående moms att dra av"
