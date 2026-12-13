"""Port of lib/bookkeeping/__tests__/category-mapping.test.ts (96 cases, it.each expanded).

Owner stubs (ledger's resolveSekAmount, buildCurrencyMetadata and dimension resolver) are faked with their TS bodies
while they are stubs. The "category default -> leaf account" cases read the BAS reference: the TS collected the
"(gruppkonto)" numbers of BAS_REFERENCE, these look each resolved account up with ledger's getBASReference (the same
answer, account numbers being unique in BAS_REFERENCE), and are needs_stub until ledger lands.
"""

import re
from decimal import Decimal
from typing import Any

import pytest
from api.accounts import service as accounts
from api.bookkeeping.category_mapping import (
  build_mapping_result_from_category,
  get_category_account_mapping,
  get_default_account_for_category,
  get_default_vat_treatment_for_category,
  get_expense_account_for_category,
)
from api.bookkeeping.transaction_entries import build_transaction_entry_lines
from api.money import js_round2
from api.reports.service import rutor_from_totals
from api.tests.bookkeeping.counterparty_fakes import fake_counterparty_owner_stubs
from api.tests.fixtures.accounted_rows import make_transaction
from api.tests.port_manifest import behind_pin

BAS_REFERENCE_STUB = "api.accounts.service.get_bas_reference"
# category-mapping.ts at f55bc8614 (crm#1136 refunds, the momsfri account per legal form, goods accounts, 6072) is
# bookkeeping.delta.18.
CATEGORY_HEAD = behind_pin("files", "src/lib/bookkeeping/category-mapping.ts", "category-mapping.ts at f55bc8614")
# The goods accounts also need getRevenueAccount's goods option (invoice-accounts.ts, bookkeeping.delta.20), and a
# refund's moms lines the head transaction-entries.ts (bookkeeping.delta.22): those cases wait for both owners.
INVOICE_ACCOUNTS_HEAD = behind_pin("files", "src/lib/bookkeeping/invoice-accounts.ts", "getRevenueAccount's goods option")
TRANSACTION_ENTRIES_HEAD = behind_pin(
  "files", "src/lib/bookkeeping/transaction-entries.ts", "the moms taken back on a refund sits beside the debited business line"
)


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_counterparty_owner_stubs(monkeypatch)


def _lines(result: Any) -> list[tuple[str, Decimal, Decimal]]:
  return [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in result["vat_lines"]]


def _find(result: Any, account: str) -> Any:
  return next((line for line in result["vat_lines"] if line["account_number"] == account), None)


def _raises(pattern: str, *args: Any) -> None:
  with pytest.raises(RuntimeError, match=re.compile(pattern)):
    build_mapping_result_from_category(*args)


class TestGetCategoryAccountMapping:
  def test_maps_income_products_to_3001(self) -> None:
    assert get_category_account_mapping("income_products", 1000, True, "enskild_firma")["creditAccount"] == "3001"

  def test_income_products_matches_income_services_account(self) -> None:
    products = get_category_account_mapping("income_products", 1000, True, "enskild_firma")
    services = get_category_account_mapping("income_services", 1000, True, "enskild_firma")
    assert products["creditAccount"] == services["creditAccount"]

  def test_maps_expense_office_to_6110(self) -> None:
    assert get_category_account_mapping("expense_office", -500, True, "enskild_firma")["debitAccount"] == "6110"

  def test_education_defaults_to_6991_for_enskild_firma(self) -> None:
    assert get_category_account_mapping("expense_education", -500, True, "enskild_firma")["debitAccount"] == "6991"

  def test_education_uses_7610_for_aktiebolag(self) -> None:
    assert get_category_account_mapping("expense_education", -500, True, "aktiebolag")["debitAccount"] == "7610"

  def test_education_uses_6991_for_an_ideell_forening(self) -> None:
    assert get_category_account_mapping("expense_education", -500, True, "ideell_forening")["debitAccount"] == "6991"

  def test_settles_a_private_forening_transaction_on_2890(self) -> None:
    assert get_category_account_mapping("private", -500, False, "ideell_forening")["debitAccount"] == "2890"
    assert get_category_account_mapping("private", 500, False, "ideell_forening")["creditAccount"] == "2890"


class TestGetExpenseAccountForCategory:
  def test_returns_none_for_non_expense_categories(self) -> None:
    assert get_expense_account_for_category("income_services") is None

  def test_returns_correct_accounts_for_expense_categories(self) -> None:
    assert get_expense_account_for_category("expense_equipment") == "5410"
    assert get_expense_account_for_category("expense_office") == "6110"
    assert get_expense_account_for_category("expense_bank_fees") == "6570"


class TestGetDefaultAccountForCategory:
  def test_returns_expense_account_for_expense_categories(self) -> None:
    assert get_default_account_for_category("expense_equipment", "enskild_firma") == "5410"
    assert get_default_account_for_category("expense_software", "enskild_firma") == "5420"
    assert get_default_account_for_category("expense_travel", "enskild_firma") == "5890"
    assert get_default_account_for_category("expense_office", "enskild_firma") == "6110"
    assert get_default_account_for_category("expense_bank_fees", "enskild_firma") == "6570"

  def test_returns_income_account_for_income_categories(self) -> None:
    assert get_default_account_for_category("income_services", "enskild_firma") == "3001"
    assert get_default_account_for_category("income_products", "enskild_firma") == "3001"
    assert get_default_account_for_category("income_other", "enskild_firma") == "3999"

  def test_returns_the_member_settlement_account_for_an_ideell_forening(self) -> None:
    assert get_default_account_for_category("private", "ideell_forening") == "2890"

  def test_returns_private_account_for_enskild_firma(self) -> None:
    assert get_default_account_for_category("private", "enskild_firma") == "2013"

  def test_returns_private_account_for_aktiebolag(self) -> None:
    assert get_default_account_for_category("private", "aktiebolag") == "2893"

  def test_returns_entity_specific_education_account(self) -> None:
    assert get_default_account_for_category("expense_education", "enskild_firma") == "6991"
    assert get_default_account_for_category("expense_education", "aktiebolag") == "7610"

  def test_returns_fallback_for_uncategorized(self) -> None:
    assert get_default_account_for_category("uncategorized", "enskild_firma") == "6991"


class TestReverseChargeHandling:
  def test_generates_fiktiv_moms_lines_for_reverse_charge_expense(self) -> None:
    result = build_mapping_result_from_category("expense_software", make_transaction(amount=-1000), True, "enskild_firma", "reverse_charge")
    debit_line = _find(result, "2645")
    assert debit_line is not None
    assert debit_line["debit_amount"] == 250
    assert debit_line["credit_amount"] == 0
    credit_line = _find(result, "2614")
    assert credit_line is not None
    assert credit_line["debit_amount"] == 0
    assert credit_line["credit_amount"] == 250

  def test_emits_the_basis_pair_beside_the_fiktiv_pair_and_the_verifikat_balances(self) -> None:
    # #2919: the category path used to post only the fiktiv pair, leaving rutor 20-24 empty next to ruta 30.
    tx = make_transaction(amount=-250, description="GOOGLE PLAY")
    result = build_mapping_result_from_category("expense_software", tx, True, "aktiebolag", "reverse_charge")
    assert _lines(result) == [("2645", 62.5, 0), ("2614", 0, 62.5), ("4535", 250, 0), ("4598", 0, 250)]
    lines = build_transaction_entry_lines(tx, result)
    assert sum(Decimal(str(line["debit_amount"])) for line in lines) == sum(Decimal(str(line["credit_amount"])) for line in lines)
    # The cost line keeps the full amount: reverse charge adds no deduction.
    assert next(line for line in lines if line["account_number"] == "5420")["debit_amount"] == 250
    assert next(line for line in lines if line["account_number"] == "1930")["credit_amount"] == 250

  def test_plain_reverse_charge_books_the_eu_services_basis_by_default(self) -> None:
    tx = make_transaction(amount=-1000)
    plain = build_mapping_result_from_category("expense_software", tx, True, "enskild_firma", "reverse_charge")
    explicit = build_mapping_result_from_category("expense_software", tx, True, "enskild_firma", "reverse_charge", None, None, "eu_services")
    assert plain["vat_lines"] == explicit["vat_lines"]
    assert _find(plain, "4535")["debit_amount"] == 1000

  @pytest.mark.parametrize(("kind", "basis_account"), [("non_eu_services", "4531"), ("eu_goods", "4515"), ("eu_services", "4535")])
  def test_an_explicit_kind_puts_the_basis_on(self, kind: Any, basis_account: str) -> None:
    result = build_mapping_result_from_category("expense_software", make_transaction(amount=-1000), True, "enskild_firma", "reverse_charge", None, None, kind)
    assert [line["account_number"] for line in result["vat_lines"]] == ["2645", "2614", basis_account, "4598"]
    assert _find(result, basis_account)["debit_amount"] == 1000
    assert _find(result, "4598")["credit_amount"] == 1000

  def test_takes_the_basis_in_sek_for_a_foreign_currency_purchase(self) -> None:
    tx = make_transaction(amount=-100, currency="EUR", amount_sek=-1150, exchange_rate=11.5)
    result = build_mapping_result_from_category("expense_software", tx, True, "aktiebolag", "reverse_charge")
    assert _find(result, "2614")["credit_amount"] == Decimal("287.5")
    assert _find(result, "4535")["debit_amount"] == 1150
    assert _find(result, "4598")["credit_amount"] == 1150

  def test_never_adds_a_basis_pair_for_a_refund_or_for_income(self) -> None:
    refund = build_mapping_result_from_category("expense_software", make_transaction(amount=1000), True, "enskild_firma", "reverse_charge")
    assert not any(line["account_number"] == "4598" for line in refund["vat_lines"])

  def test_does_not_generate_regular_input_vat_for_reverse_charge(self) -> None:
    result = build_mapping_result_from_category("expense_equipment", make_transaction(amount=-1000), True, "enskild_firma", "reverse_charge")
    assert not any(line["account_number"] == "2641" for line in result["vat_lines"])

  def test_does_not_generate_vat_lines_for_reverse_charge_on_income(self) -> None:
    result = build_mapping_result_from_category("income_services", make_transaction(amount=1000), True, "enskild_firma", "reverse_charge")
    assert result["vat_lines"] == []

  def test_does_not_generate_vat_lines_for_reverse_charge_on_private_transactions(self) -> None:
    result = build_mapping_result_from_category("expense_software", make_transaction(amount=-1000), False, "enskild_firma", "reverse_charge")
    assert result["vat_lines"] == []


class TestVatAmountOverride:
  # Restaurant receipt 415.80 kr incl. dricks: the receipt's actual 12% VAT is 42.43 kr, lower than rate-extraction
  # 44.55 kr, because dricks carries no moms. The override must win over the computed amount.
  def test_uses_the_underlag_vat_instead_of_rate_extraction_for_an_expense(self) -> None:
    result = build_mapping_result_from_category("expense_representation", make_transaction(amount=-415.8), True, "enskild_firma", "reduced_12", 42.43)
    assert len(result["vat_lines"]) == 1
    assert result["vat_lines"][0]["account_number"] == "2641"
    assert result["vat_lines"][0]["debit_amount"] == Decimal("42.43")
    assert result["vat_lines"][0]["description"] == "Ingående moms (enligt underlag)"

  def test_without_override_the_computed_amount_is_unchanged(self) -> None:
    result = build_mapping_result_from_category("expense_representation", make_transaction(amount=-415.8), True, "enskild_firma", "reduced_12")
    assert len(result["vat_lines"]) == 1
    assert result["vat_lines"][0]["debit_amount"] == Decimal("44.55")
    assert result["vat_lines"][0]["description"] == "Ingående moms 12%"

  def test_null_override_behaves_like_no_override(self) -> None:
    result = build_mapping_result_from_category("expense_representation", make_transaction(amount=-415.8), True, "enskild_firma", "reduced_12", None)
    assert result["vat_lines"][0]["debit_amount"] == Decimal("44.55")

  def test_rejects_override_0_pointing_to_vat_treatment_exempt(self) -> None:
    _raises("exempt", "expense_office", make_transaction(amount=-500), True, "enskild_firma", "standard_25", 0)

  def test_overrides_output_vat_on_income(self) -> None:
    result = build_mapping_result_from_category("income_services", make_transaction(amount=1000), True, "enskild_firma", "standard_25", 180)
    assert len(result["vat_lines"]) == 1
    assert result["vat_lines"][0]["account_number"] == "2611"
    assert result["vat_lines"][0]["credit_amount"] == 180
    assert result["vat_lines"][0]["description"] == "Utgående moms (enligt underlag)"

  def test_rejects_an_override_above_the_25_percent_extraction_bound(self) -> None:
    # max possible Swedish VAT on 415.80 gross is 83.16 (25% extraction)
    _raises("exceeds the maximum possible Swedish VAT", "expense_representation", make_transaction(amount=-415.8), True, "enskild_firma", "reduced_12", 100)

  def test_rejects_a_negative_override(self) -> None:
    _raises("positive", "expense_office", make_transaction(amount=-500), True, "enskild_firma", "standard_25", -1)

  def test_rejects_an_override_combined_with_reverse_charge(self) -> None:
    _raises("cannot be combined", "expense_software", make_transaction(amount=-1000), True, "enskild_firma", "reverse_charge", 50)

  def test_treatment_incompatibility_wins_over_the_bound_check(self) -> None:
    # 500 also exceeds maxVat (200), but the actual mistake is the treatment.
    _raises("cannot be combined", "expense_software", make_transaction(amount=-1000), True, "enskild_firma", "reverse_charge", 500)

  def test_rejects_an_override_on_a_vat_less_treatment(self) -> None:
    _raises("cannot be combined", "expense_software", make_transaction(amount=-1000), True, "enskild_firma", "exempt", 50)

  def test_rejects_an_override_on_a_vat_exempt_default_category(self) -> None:
    _raises("cannot be combined", "expense_bank_fees", make_transaction(amount=-100), True, "enskild_firma", None, 10)

  def test_rejects_an_override_on_private_transactions(self) -> None:
    _raises("cannot be combined", "private", make_transaction(amount=-500), False, "enskild_firma", None, 50)


class TestForeignCurrency:
  # A 79.34 USD Stripe payment with 15.87 USD moms validated the override against the USD gross but posted 15.87 kr
  # to 2611. All journal lines are SEK: every figure derived from transaction.amount converts like the gross.
  def test_converts_a_vat_amount_override_on_usd_income_to_sek(self) -> None:
    tx = make_transaction(amount=79.34, currency="USD", exchange_rate=9.51)
    result = build_mapping_result_from_category("income_services", tx, True, "enskild_firma", "standard_25", 15.87)
    assert len(result["vat_lines"]) == 1
    assert result["vat_lines"][0]["account_number"] == "2611"
    # gross SEK = round(79.34 * 9.51) = 754.52; 15.87 * 754.52 / 79.34 = 150.92
    assert result["vat_lines"][0]["credit_amount"] == Decimal("150.92")

  def test_derives_auto_vat_from_the_sek_gross_not_the_foreign_amount(self) -> None:
    tx = make_transaction(amount=100, currency="USD", amount_sek=1000)
    result = build_mapping_result_from_category("income_services", tx, True, "enskild_firma", "standard_25")
    assert len(result["vat_lines"]) == 1
    assert result["vat_lines"][0]["credit_amount"] == 200  # not 20

  def test_scales_the_override_by_amount_sek_when_present(self) -> None:
    tx = make_transaction(amount=100, currency="USD", amount_sek=950, exchange_rate=10)
    result = build_mapping_result_from_category("income_services", tx, True, "enskild_firma", "standard_25", 20)
    assert result["vat_lines"][0]["credit_amount"] == 190

  def test_books_reverse_charge_fiktiv_moms_off_the_sek_value_for_an_eur_expense(self) -> None:
    tx = make_transaction(amount=-1000, currency="EUR", exchange_rate=11)
    result = build_mapping_result_from_category("expense_software", tx, True, "enskild_firma", "reverse_charge")
    assert _find(result, "2645")["debit_amount"] == 2750  # 25% of 11 000 kr, not of 1 000 EUR
    assert _find(result, "2614")["credit_amount"] == 2750

  def test_still_bounds_the_override_in_the_transaction_currency_and_names_it(self) -> None:
    tx = make_transaction(amount=100, currency="USD", amount_sek=1000)
    _raises("exceeds the maximum possible Swedish VAT on 100 USD", "income_services", tx, True, "enskild_firma", "standard_25", 25)

  def test_keeps_sek_transactions_byte_identical(self) -> None:
    result = build_mapping_result_from_category("expense_representation", make_transaction(amount=-415.8), True, "enskild_firma", "reduced_12", 42.43)
    assert result["vat_lines"][0]["debit_amount"] == Decimal("42.43")


ALL_CATEGORIES = [
  "income_services",
  "income_products",
  "income_other",
  "expense_equipment",
  "expense_software",
  "expense_travel",
  "expense_office",
  "expense_marketing",
  "expense_professional_services",
  "expense_education",
  "expense_bank_fees",
  "expense_card_fees",
  "expense_currency_exchange",
  "expense_other",
  "private",
  "uncategorized",
]


@pytest.mark.parametrize("category", ALL_CATEGORIES)
def test_returns_non_empty_debit_account_and_credit_account(category: str) -> None:
  tx = make_transaction(amount=1000 if category.startswith("income") else -1000)
  result = build_mapping_result_from_category(category, tx, category != "private", "enskild_firma")
  assert result["debit_account"]
  assert result["credit_account"]


class TestGetDefaultVatTreatmentForCategory:
  def test_returns_standard_25_for_regular_expense_categories(self) -> None:
    assert get_default_vat_treatment_for_category("expense_equipment") == "standard_25"
    assert get_default_vat_treatment_for_category("expense_software") == "standard_25"
    assert get_default_vat_treatment_for_category("expense_travel") == "standard_25"

  def test_returns_standard_25_for_income_categories(self) -> None:
    assert get_default_vat_treatment_for_category("income_services") == "standard_25"
    assert get_default_vat_treatment_for_category("income_products") == "standard_25"

  def test_returns_none_for_vat_exempt_categories(self) -> None:
    assert get_default_vat_treatment_for_category("expense_bank_fees") is None
    assert get_default_vat_treatment_for_category("expense_card_fees") is None
    assert get_default_vat_treatment_for_category("expense_currency_exchange") is None

  def test_returns_none_for_private_transactions(self) -> None:
    assert get_default_vat_treatment_for_category("private") is None

  def test_returns_none_for_uncategorized(self) -> None:
    assert get_default_vat_treatment_for_category("uncategorized") is None


class TestRepresentationVat:
  def test_default_vat_treatment_is_reduced_12_for_representation(self) -> None:
    assert get_default_vat_treatment_for_category("expense_representation") == "reduced_12"

  def test_mapping_has_vat_treatment_reduced_12_for_representation(self) -> None:
    result = get_category_account_mapping("expense_representation", -500, True, "enskild_firma")
    assert result["vatTreatment"] == "reduced_12"

  def test_build_generates_a_12_percent_vat_line_for_representation(self) -> None:
    result = build_mapping_result_from_category("expense_representation", make_transaction(amount=-500), True, "enskild_firma")
    assert len(result["vat_lines"]) == 1
    assert result["vat_lines"][0]["account_number"] == "2641"

  # accounted#86: the category is a meal nearly always, and a meal is not income-tax deductible since 2017 (IL 16 kap.
  # 2 §): 6072, not 6071.
  @CATEGORY_HEAD
  def test_books_representation_on_6072_representation_ej_avdragsgill_for_every_form(self) -> None:
    for form in ("enskild_firma", "aktiebolag", "ekonomisk_forening", "ideell_forening"):
      assert get_default_account_for_category("expense_representation", form) == "6072"
      assert get_category_account_mapping("expense_representation", -500, True, form)["debitAccount"] == "6072"
    assert get_expense_account_for_category("expense_representation") == "6072"
    tx = make_transaction(amount=-500)
    assert build_mapping_result_from_category("expense_representation", tx, True, "aktiebolag")["debit_account"] == "6072"


INCOME_CASES = [
  ("standard_25", "3001"),
  ("reduced_12", "3002"),
  ("reduced_6", "3003"),
  ("export", "3305"),
  ("reverse_charge", "3308"),
  pytest.param("exempt", "3100", marks=CATEGORY_HEAD),
]


class TestIncomeAccountByVatTreatment:
  @pytest.mark.parametrize(("vat", "expected_account"), INCOME_CASES)
  def test_income_services_maps(self, vat: str, expected_account: str) -> None:
    assert get_category_account_mapping("income_services", 1000, True, "enskild_firma", vat)["creditAccount"] == expected_account

  @pytest.mark.parametrize(
    ("vat", "expected_account"),
    [
      *INCOME_CASES[:3],
      INCOME_CASES[5],
      pytest.param("export", "3105", marks=[CATEGORY_HEAD, INVOICE_ACCOUNTS_HEAD]),
      pytest.param("reverse_charge", "3108", marks=[CATEGORY_HEAD, INVOICE_ACCOUNTS_HEAD]),
    ],
  )
  def test_income_products_maps(self, vat: str, expected_account: str) -> None:
    assert get_category_account_mapping("income_products", 1000, True, "enskild_firma", vat)["creditAccount"] == expected_account

  def test_income_other_always_returns_3999(self) -> None:
    for vat in ("standard_25", "reduced_12", "reduced_6", "export", "reverse_charge", "exempt"):
      assert get_category_account_mapping("income_other", 1000, True, "enskild_firma", vat)["creditAccount"] == "3999"

  def test_defaults_to_3001_when_no_vat_treatment_provided(self) -> None:
    assert get_category_account_mapping("income_services", 1000, True, "enskild_firma")["creditAccount"] == "3001"


class TestPrivateAccounts:
  def test_ef_withdrawal_uses_2013(self) -> None:
    result = get_category_account_mapping("private", -500, False, "enskild_firma")
    assert result["debitAccount"] == "2013"
    assert result["creditAccount"] == "1930"

  def test_ef_deposit_uses_2018(self) -> None:
    result = get_category_account_mapping("private", 500, False, "enskild_firma")
    assert result["debitAccount"] == "1930"
    assert result["creditAccount"] == "2018"

  def test_ab_uses_2893_for_both_withdrawal_and_deposit(self) -> None:
    assert get_category_account_mapping("private", -500, False, "aktiebolag")["debitAccount"] == "2893"
    assert get_category_account_mapping("private", 500, False, "aktiebolag")["creditAccount"] == "2893"

  def test_default_account_still_returns_2013_for_ef(self) -> None:
    assert get_default_account_for_category("private", "enskild_firma") == "2013"


class TestIncomingExpenseRefund:
  def test_mapping_swaps_accounts(self) -> None:
    result = get_category_account_mapping("expense_software", 500, True, "enskild_firma")
    assert result["debitAccount"] == "1930"
    assert result["creditAccount"] == "5420"

  def test_vat_exempt_expense_refund_has_no_vat_treatment(self) -> None:
    result = get_category_account_mapping("expense_bank_fees", 100, True, "enskild_firma")
    assert result["debitAccount"] == "1930"
    assert result["creditAccount"] == "6570"
    assert result["vatTreatment"] is None

  def test_build_generates_credit_line_on_2641_for_expense_refund(self) -> None:
    result = build_mapping_result_from_category("expense_software", make_transaction(amount=1000), True, "enskild_firma")
    assert len(result["vat_lines"]) == 1
    assert result["vat_lines"][0]["account_number"] == "2641"
    assert result["vat_lines"][0]["credit_amount"] == 200
    assert result["vat_lines"][0]["debit_amount"] == 0

  def test_build_uses_aterforing_description_for_expense_refund_vat(self) -> None:
    result = build_mapping_result_from_category("expense_software", make_transaction(amount=1000), True, "enskild_firma")
    assert result["vat_lines"][0]["description"] == "Återföring ingående moms 25%"

  def test_build_generates_no_vat_line_for_vat_exempt_expense_refund(self) -> None:
    result = build_mapping_result_from_category("expense_bank_fees", make_transaction(amount=100), True, "enskild_firma")
    assert result["vat_lines"] == []

  def test_build_maps_debit_credit_correctly(self) -> None:
    result = build_mapping_result_from_category("expense_software", make_transaction(amount=1250), True, "enskild_firma")
    assert result["debit_account"] == "1930"
    assert result["credit_account"] == "5420"

  def test_vat_amount_override_on_expense_refund_uses_aterforing_description(self) -> None:
    result = build_mapping_result_from_category("expense_software", make_transaction(amount=1250), True, "enskild_firma", "standard_25", 200)
    assert len(result["vat_lines"]) == 1
    assert result["vat_lines"][0]["credit_amount"] == 200
    assert result["vat_lines"][0]["description"] == "Återföring ingående moms (enligt underlag)"


GUARDED_CATEGORIES = [
  "income_services",
  "income_products",
  "income_other",
  "expense_equipment",
  "expense_software",
  "expense_travel",
  "expense_office",
  "expense_marketing",
  "expense_professional_services",
  "expense_representation",
  "expense_consumables",
  "expense_vehicle",
  "expense_telecom",
  "expense_education",
  "expense_bank_fees",
  "expense_card_fees",
  "expense_currency_exchange",
  "expense_other",
  "private",
  "uncategorized",
]


def _is_group_account(account_number: str) -> bool:
  """BAS encodes the parent/leaf distinction in account_name via the "(gruppkonto)" suffix."""
  reference = accounts.get_bas_reference(account_number)
  return reference is not None and "(gruppkonto)" in reference["account_name"]


class TestLeafAccountGuarantee:
  @pytest.mark.needs_stub(BAS_REFERENCE_STUB)
  @pytest.mark.parametrize("category", GUARDED_CATEGORIES)
  def test_default_does_not_resolve_to_a_gruppkonto(self, category: str) -> None:
    for entity_type in ("enskild_firma", "aktiebolag", "ideell_forening"):
      assert _is_group_account(get_default_account_for_category(category, entity_type)) is False

  @pytest.mark.needs_stub(BAS_REFERENCE_STUB)
  def test_uncategorized_positive_amount_does_not_credit_a_gruppkonto(self) -> None:
    result = get_category_account_mapping("uncategorized", 1000, True, "enskild_firma")
    assert _is_group_account(result["creditAccount"]) is False

  def test_expense_telecom_resolves_to_6230(self) -> None:
    assert get_default_account_for_category("expense_telecom", "enskild_firma") == "6230"

  def test_expense_travel_resolves_to_5890(self) -> None:
    assert get_default_account_for_category("expense_travel", "enskild_firma") == "5890"

  def test_income_other_resolves_to_3999(self) -> None:
    assert get_default_account_for_category("income_other", "enskild_firma") == "3999"


class TestVatRegistration:
  def _expense(self) -> dict[str, Any]:
    return make_transaction(amount=-1250, description="Adobe")

  def _income(self) -> dict[str, Any]:
    return make_transaction(amount=1250, description="Faktura 12")

  def test_a_registered_company_books_exactly_as_before(self) -> None:
    expense, income = self._expense(), self._income()
    baseline = build_mapping_result_from_category("expense_software", expense, True, "aktiebolag")
    for flag in (True, None):
      assert build_mapping_result_from_category("expense_software", expense, True, "aktiebolag", None, None, flag) == baseline
    assert baseline["debit_account"] == "5420"
    assert [(line["account_number"], line["debit_amount"]) for line in baseline["vat_lines"]] == [("2641", 250)]

    income_baseline = build_mapping_result_from_category("income_services", income, True, "aktiebolag")
    for flag in (True, None):
      assert build_mapping_result_from_category("income_services", income, True, "aktiebolag", None, None, flag) == income_baseline
    assert income_baseline["credit_account"] == "3001"
    assert [(line["account_number"], line["credit_amount"]) for line in income_baseline["vat_lines"]] == [("2611", 250)]

  def test_a_non_registered_company_books_an_expense_gross_with_no_ingaende_moms(self) -> None:
    result = build_mapping_result_from_category("expense_software", self._expense(), True, "ideell_forening", None, None, False)
    assert result["debit_account"] == "5420"
    assert result["credit_account"] == "1930"
    assert result["vat_lines"] == []
    assert get_category_account_mapping("expense_software", -1250, True, "ideell_forening", None, False)["vatTreatment"] == "exempt"

  @CATEGORY_HEAD
  def test_a_non_registered_company_books_income_as_a_momsfri_supply_the_forms_momsfri_account(self) -> None:
    result = build_mapping_result_from_category("income_services", self._income(), True, "ideell_forening", None, None, False)
    assert result["credit_account"] == "3100"
    assert result["vat_lines"] == []
    mapping = get_category_account_mapping("income_services", 1250, True, "ideell_forening", None, False)
    assert mapping["vatTreatment"] == "exempt"

  def test_applies_to_every_legal_form(self) -> None:
    for form in ("enskild_firma", "aktiebolag"):
      result = build_mapping_result_from_category("expense_office", self._expense(), True, form, None, None, False)
      assert result["vat_lines"] == []
      assert result["debit_account"] == "6110"

  def test_keeps_reverse_charge_for_a_non_registered_company(self) -> None:
    expense = self._expense()
    registered = build_mapping_result_from_category("expense_professional_services", expense, True, "aktiebolag", "reverse_charge")
    not_registered = build_mapping_result_from_category("expense_professional_services", expense, True, "aktiebolag", "reverse_charge", None, False)
    assert not_registered["vat_lines"] == registered["vat_lines"]
    assert any(line["account_number"] == "2645" for line in not_registered["vat_lines"])
    assert any(line["account_number"] == "2614" for line in not_registered["vat_lines"])

  def test_refuses_a_vat_amount_override_for_a_non_registered_company(self) -> None:
    _raises("not VAT-registered", "expense_software", self._expense(), True, "aktiebolag", "standard_25", 100, False)

  def test_the_category_default_resolves_to_exempt_only_for_an_explicit_false(self) -> None:
    assert get_default_vat_treatment_for_category("expense_software", False) == "exempt"
    assert get_default_vat_treatment_for_category("expense_representation", False) == "exempt"
    assert get_default_vat_treatment_for_category("expense_software", True) == "standard_25"
    assert get_default_vat_treatment_for_category("expense_software", None) == "standard_25"
    assert get_default_vat_treatment_for_category("expense_software") == "standard_25"
    assert get_default_vat_treatment_for_category("expense_bank_fees", False) is None
    assert get_default_vat_treatment_for_category("private", False) is None


# crm#1136: money out on an income category is a refund to a customer. It used to book as a sale (debit bank, credit
# revenue) with no moms, because the income branch never looked at the sign. A refund reverses the original entry
# (swedish-daily-bookkeeping, payment-providers.md §10: debit 30xx and 26xx, credit the account the money left;
# swedish-invoice-compliance, invoice-rules.md §5: mirror reversal of the original). The momsdeklaration reads each box
# off the account balance (ACCOUNT_RUTA), so the debit on 26x1 lowers ruta 10/11/12 and the debit on the revenue account
# lowers its box.

Line = tuple[str, Decimal, Decimal]
INCOME_CATEGORIES = ["income_services", "income_products", "income_other"]


def _entry_lines(category: str, amount: float, vat: str | None = None, vat_registered: bool | None = None, *, override: Any = None) -> list[Line]:
  tx = make_transaction(amount=amount)
  mapping = build_mapping_result_from_category(category, tx, True, "enskild_firma", vat, override, vat_registered)
  return [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in build_transaction_entry_lines(tx, mapping)]


def _assert_balanced(lines: list[Line]) -> None:
  debit = sum(round(Decimal(d) * 100) for _, d, _ in lines)
  credit = sum(round(Decimal(c) * 100) for _, _, c in lines)
  assert debit == credit
  assert debit > 0


def _mirrored(lines: list[Line]) -> list[Line]:
  """The same lines with debit and credit swapped, in a comparable order."""
  return sorted((account, credit, debit) for account, debit, credit in lines)


def _d(lines: list[tuple[str, Any, Any]]) -> list[Line]:
  return [(account, Decimal(str(debit)), Decimal(str(credit))) for account, debit, credit in lines]


# A refund of 125,00 kr. The revenue account follows the treatment for the services and products categories
# (3001/3002/3003, 3004 momsfri, 3305 export, 3308 EU services); income_other stays on 3999.
REFUNDS: list[dict[str, Any]] = [
  {"vat": "standard_25", "revenue": "3001", "vat_account": "2611", "net": "100", "moms": "25"},
  {"vat": "reduced_12", "revenue": "3002", "vat_account": "2621", "net": "111.61", "moms": "13.39"},
  {"vat": "reduced_6", "revenue": "3003", "vat_account": "2631", "net": "117.92", "moms": "7.08"},
  {"vat": "exempt", "revenue": "3100", "vat_account": None, "net": "125", "moms": "0"},
  {"vat": "export", "revenue": "3305", "goods": "3105", "vat_account": None, "net": "125", "moms": "0"},
  {"vat": "reverse_charge", "revenue": "3308", "goods": "3108", "vat_account": None, "net": "125", "moms": "0"},
]


def _refund_params() -> list[Any]:
  params = []
  for category in INCOME_CATEGORIES:
    for refund in REFUNDS:
      marks = [
        *([INVOICE_ACCOUNTS_HEAD] if category == "income_products" and refund.get("goods") else []),
        *([TRANSACTION_ENTRIES_HEAD] if refund["vat_account"] else []),
      ]
      params.append(pytest.param(category, refund, id=f"{category}-{refund['vat']}", marks=marks))
  return params


class TestRefundToACustomer:
  @pytest.mark.parametrize(("category", "refund"), _refund_params())
  @CATEGORY_HEAD
  def test_debits_revenue_and_the_moms_it_carried_credits_the_bank(self, category: str, refund: dict[str, Any]) -> None:
    revenue_account = (
      "3999" if category == "income_other" else (refund.get("goods") or refund["revenue"]) if category == "income_products" else refund["revenue"]
    )
    lines = _entry_lines(category, -125, refund["vat"])
    expected = (
      _d([(refund["vat_account"], refund["moms"], 0), (revenue_account, refund["net"], 0), ("1930", 0, 125)])
      if refund["vat_account"]
      else _d([(revenue_account, 125, 0), ("1930", 0, 125)])
    )
    assert lines == expected
    _assert_balanced(lines)
    # No reverse-charge self-assessment and no ingående moms on a refund of a sale.
    assert not any(account in ("2641", "2645", "2614", "4535", "4598") for account, _, _ in lines)

  @pytest.mark.parametrize(("category", "refund"), _refund_params())
  @CATEGORY_HEAD
  def test_is_the_sale_of_the_same_amount_with_every_side_swapped(self, category: str, refund: dict[str, Any]) -> None:
    assert sorted(_entry_lines(category, -125, refund["vat"])) == _mirrored(_entry_lines(category, 125, refund["vat"]))

  @pytest.mark.parametrize("category", INCOME_CATEGORIES)
  def test_without_a_stated_treatment_refunds_at_the_category_default(self, category: str) -> None:
    # 25 %
    assert _entry_lines(category, -125) == _entry_lines(category, -125, "standard_25")

  @pytest.mark.parametrize("category", INCOME_CATEGORIES)
  @CATEGORY_HEAD
  def test_a_company_that_is_not_vat_registered_refunds_gross_on_the_momsfri_account_as_it_sold(self, category: str) -> None:
    lines = _entry_lines(category, -125, "standard_25", False)
    assert lines == _d([("3999" if category == "income_other" else "3100", 125, 0), ("1930", 0, 125)])
    assert sorted(lines) == _mirrored(_entry_lines(category, 125, "standard_25", False))

  @CATEGORY_HEAD
  def test_get_category_account_mapping_puts_revenue_on_the_debit_side(self) -> None:
    assert get_category_account_mapping("income_services", -125, True, "enskild_firma", "standard_25") == {
      "debitAccount": "3001",
      "creditAccount": "1930",
      "vatTreatment": "standard_25",
    }

  @CATEGORY_HEAD
  @TRANSACTION_ENTRIES_HEAD
  def test_names_the_moms_line_as_a_reversal_of_utgaende_moms(self) -> None:
    tx = make_transaction(amount=-125)
    by_rate = build_mapping_result_from_category("income_services", tx, True, "enskild_firma", "reduced_12")
    assert [
      {**line, "debit_amount": Decimal(str(line["debit_amount"])), "credit_amount": Decimal(str(line["credit_amount"]))} for line in by_rate["vat_lines"]
    ] == [{"account_number": "2621", "debit_amount": Decimal("13.39"), "credit_amount": 0, "description": "Återföring utgående moms 12%"}]
    by_underlag = build_mapping_result_from_category("income_services", tx, True, "enskild_firma", "standard_25", 20)
    assert [
      {**line, "debit_amount": Decimal(str(line["debit_amount"])), "credit_amount": Decimal(str(line["credit_amount"]))} for line in by_underlag["vat_lines"]
    ] == [{"account_number": "2611", "debit_amount": 20, "credit_amount": 0, "description": "Återföring utgående moms (enligt underlag)"}]
    # The revenue line absorbs the difference, so the entry still balances on the gross.
    assert [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in build_transaction_entry_lines(tx, by_underlag)] == _d(
      [("2611", 20, 0), ("3001", 105, 0), ("1930", 0, 125)]
    )

  @CATEGORY_HEAD
  @TRANSACTION_ENTRIES_HEAD
  def test_takes_the_moms_in_sek_for_a_refund_in_a_foreign_currency(self) -> None:
    tx = make_transaction(amount=-79.34, currency="USD", amount_sek=-754.52, exchange_rate=9.51)
    mapping = build_mapping_result_from_category("income_services", tx, True, "enskild_firma", "standard_25")
    lines = [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in build_transaction_entry_lines(tx, mapping)]
    assert lines == _d([("2611", "150.9", 0), ("3001", "603.62", 0), ("1930", 0, "754.52")])
    _assert_balanced(lines)

  def test_a_zero_amount_has_no_direction_and_keeps_the_categorys_own_sides(self) -> None:
    services = get_category_account_mapping("income_services", 0, True, "enskild_firma")
    assert (services["debitAccount"], services["creditAccount"]) == ("1930", "3001")
    software = get_category_account_mapping("expense_software", 0, True, "enskild_firma")
    assert (software["debitAccount"], software["creditAccount"]) == ("5420", "1930")


# The momsdeklaration is a projection of account balances (ACCOUNT_RUTA in lib/reports/vat-declaration.ts: a
# credit-side account counts credit minus debit), with no tag on the line. So the refund's debits must land on the very
# accounts the sale credited, or the boxes would not come back down.
RUTOR = "api.reports.service.rutor_from_totals (src/lib/reports/vat-declaration.ts, reports)"


def _totals_of(rows: list[tuple[str, float, str]]) -> dict[str, dict[str, Decimal]]:
  totals: dict[str, dict[str, Decimal]] = {}
  for category, amount, vat in rows:
    tx = make_transaction(amount=amount)
    mapping = build_mapping_result_from_category(category, tx, True, "enskild_firma", vat)
    for line in build_transaction_entry_lines(tx, mapping):
      t = totals.setdefault(line["account_number"], {"debit": Decimal(0), "credit": Decimal(0)})
      t["debit"] = js_round2(t["debit"] + Decimal(str(line["debit_amount"])))
      t["credit"] = js_round2(t["credit"] + Decimal(str(line["credit_amount"])))
  return totals


class TestTheMomsdeklarationReadsARefundBackOutOfTheBoxesTheSaleFilled:
  @pytest.mark.parametrize(
    ("vat", "expected"),
    [
      # Each verifikat rounds its own moms: 1 250,00 carries 250,00 / 133,93 / 70,75 and the refund of 125,00 takes
      # back 25,00 / 13,39 / 7,08.
      ("standard_25", {"ruta05": 900, "ruta10": 225}),
      ("reduced_12", {"ruta05": Decimal("1004.46"), "ruta11": Decimal("120.54")}),
      ("reduced_6", {"ruta05": Decimal("1061.33"), "ruta12": Decimal("63.67")}),
      ("exempt", {"ruta42": 1125}),
      ("export", {"ruta40": 1125}),
      ("reverse_charge", {"ruta39": 1125}),
    ],
  )
  @pytest.mark.needs_stub(RUTOR)
  def test_a_sale_of_1250_and_a_refund_of_125_leave_only_the_difference(self, vat: str, expected: dict[str, Any]) -> None:
    rutor = rutor_from_totals(_totals_of([("income_services", 1250, vat), ("income_services", -125, vat)]))
    filled = {box: Decimal(str(value)) for box, value in rutor.items() if value != 0 and box != "ruta49"}
    assert filled == expected
    # Moms att betala follows the output boxes: nothing is claimed in ruta 48.
    assert rutor["ruta48"] == 0
    assert Decimal(str(rutor["ruta49"])) == Decimal(str(expected.get("ruta10", 0) + expected.get("ruta11", 0) + expected.get("ruta12", 0)))

  @pytest.mark.parametrize("vat", ["standard_25", "reduced_12", "reduced_6", "exempt", "export", "reverse_charge"])
  @pytest.mark.needs_stub(RUTOR)
  def test_a_full_refund_empties_every_box(self, vat: str) -> None:
    rutor = rutor_from_totals(_totals_of([("income_services", 125, vat), ("income_services", -125, vat)]))
    assert all(value == 0 for value in rutor.values())


# The other three quadrants of the same rule (orientBusinessMapping), pinned line for line as they booked before
# crm#1136.
class TestACategoryOnItsOwnDirectionAndARefundFromASupplierBookAsBefore:
  @pytest.mark.parametrize(
    ("vat", "expected"),
    [
      ("standard_25", [("1930", 125, 0), ("3001", 0, 100), ("2611", 0, 25)]),
      ("reduced_12", [("1930", 125, 0), ("3002", 0, "111.61"), ("2621", 0, "13.39")]),
      ("reduced_6", [("1930", 125, 0), ("3003", 0, "117.92"), ("2631", 0, "7.08")]),
      pytest.param("exempt", [("1930", 125, 0), ("3100", 0, 125)], marks=CATEGORY_HEAD),
      ("export", [("1930", 125, 0), ("3305", 0, 125)]),
      ("reverse_charge", [("1930", 125, 0), ("3308", 0, 125)]),
    ],
  )
  def test_a_sale_money_in_on_income_services(self, vat: str, expected: list[tuple[str, Any, Any]]) -> None:
    assert _entry_lines("income_services", 125, vat) == _d(expected)

  @pytest.mark.parametrize(
    ("vat", "expected"),
    [
      ("standard_25", [("2641", 25, 0), ("5420", 100, 0), ("1930", 0, 125)]),
      ("reduced_12", [("2641", "13.39", 0), ("5420", "111.61", 0), ("1930", 0, 125)]),
      ("reduced_6", [("2641", "7.08", 0), ("5420", "117.92", 0), ("1930", 0, 125)]),
      ("exempt", [("5420", 125, 0), ("1930", 0, 125)]),
      ("export", [("5420", 125, 0), ("1930", 0, 125)]),
      (
        "reverse_charge",
        [("2645", "31.25", 0), ("2614", 0, "31.25"), ("4535", 125, 0), ("4598", 0, 125), ("5420", 125, 0), ("1930", 0, 125)],
      ),
    ],
  )
  def test_a_purchase_money_out_on_expense_software(self, vat: str, expected: list[tuple[str, Any, Any]]) -> None:
    assert _entry_lines("expense_software", -125, vat) == _d(expected)

  @pytest.mark.parametrize(
    ("vat", "expected"),
    [
      ("standard_25", [("1930", 125, 0), ("5420", 0, 100), ("2641", 0, 25)]),
      ("reduced_12", [("1930", 125, 0), ("5420", 0, "111.61"), ("2641", 0, "13.39")]),
      ("reduced_6", [("1930", 125, 0), ("5420", 0, "117.92"), ("2641", 0, "7.08")]),
      ("exempt", [("1930", 125, 0), ("5420", 0, 125)]),
      # Unchanged and pinned above ("never adds a basis pair for a refund"): a refund from a supplier under reverse
      # charge books gross, with no set.
      ("reverse_charge", [("1930", 125, 0), ("5420", 0, 125)]),
    ],
  )
  def test_a_refund_from_a_supplier_money_in_on_expense_software(self, vat: str, expected: list[tuple[str, Any, Any]]) -> None:
    assert _entry_lines("expense_software", 125, vat) == _d(expected)


# A refund books a category's accounts on the opposite sides. Learned as a "Learned: <merchant>" rule or a
# counterparty template, that pair would propose the next purchase or sale from the same counterparty backwards.
class TestARefundIsNeverLearned:
  @pytest.mark.parametrize(
    ("category", "amount"),
    [("income_services", -125), ("income_products", -125), ("income_other", -125), ("expense_software", 125), ("expense_bank_fees", 125)],
  )
  @CATEGORY_HEAD
  def test_carries_the_direction_mismatch_flag(self, category: str, amount: int) -> None:
    result = build_mapping_result_from_category(category, make_transaction(amount=amount), True, "enskild_firma")
    assert result.get("direction_mismatch") is True
    # The person chose the category: mirrored, but not review-gated.
    assert result["requires_review"] is False

  @pytest.mark.parametrize(("category", "amount"), [("income_services", 125), ("expense_software", -125), ("uncategorized", -125), ("uncategorized", 125)])
  def test_does_not_carry_the_flag(self, category: str, amount: int) -> None:
    result = build_mapping_result_from_category(category, make_transaction(amount=amount), True, "enskild_firma")
    assert "direction_mismatch" not in result

  def test_a_private_row_has_no_category_direction_in_or_out(self) -> None:
    for amount in (-125, 125):
      result = build_mapping_result_from_category("private", make_transaction(amount=amount), False, "enskild_firma")
      assert "direction_mismatch" not in result
