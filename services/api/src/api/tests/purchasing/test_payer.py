"""Port of src/lib/expenses/__tests__/payer.test.ts (purchasing.api.04) over api.expenses.payer."""

from api.expenses.payer import OWNER_FALLBACK_NAME, PAYER_ORDER, is_person_payer, owner_fallback_name, resolve_expense_liability_account


class TestOwnerFallbackName:
  def test_is_the_form_glossary_noun_agare_for_an_ab_and_an_ef_medlem_for_an_ideell_forening(self) -> None:
    assert owner_fallback_name("aktiebolag") == "Ägare"
    assert owner_fallback_name("enskild_firma") == "Ägare"
    assert owner_fallback_name("ideell_forening") == "Medlem"

  def test_keeps_the_shared_constant_while_the_form_is_not_known(self) -> None:
    assert owner_fallback_name(None) == OWNER_FALLBACK_NAME
    assert owner_fallback_name("handelsbolag") == OWNER_FALLBACK_NAME


class TestResolveExpenseLiabilityAccount:
  def test_an_employee_is_always_2820_whatever_the_entity_type(self) -> None:
    assert resolve_expense_liability_account("aktiebolag", "employee") == "2820"
    assert resolve_expense_liability_account("enskild_firma", "employee") == "2820"
    assert resolve_expense_liability_account(None, "employee") == "2820"

  def test_the_owner_is_a_creditor_in_an_ab_2893_and_makes_an_egen_insattning_in_an_ef_2018(self) -> None:
    assert resolve_expense_liability_account("aktiebolag", "owner") == "2893"
    assert resolve_expense_liability_account("enskild_firma", "owner") == "2018"

  def test_a_member_of_an_ideell_forening_is_a_plain_short_term_creditor_2890(self) -> None:
    assert resolve_expense_liability_account("ideell_forening", "owner") == "2890"
    assert resolve_expense_liability_account("ideell_forening", "employee") == "2820"

  def test_an_unknown_entity_type_falls_back_to_the_ab_rule_never_to_2018(self) -> None:
    assert resolve_expense_liability_account(None, "owner") == "2893"
    assert resolve_expense_liability_account("handelsbolag", "owner") == "2893"


class TestIsPersonPayer:
  def test_only_owner_and_employee_are_people(self) -> None:
    assert is_person_payer("owner") is True
    assert is_person_payer("employee") is True
    assert is_person_payer("company") is False
    assert is_person_payer("unpaid") is False
    assert is_person_payer(None) is False

  def test_the_select_lists_every_answer_exactly_once(self) -> None:
    assert sorted(PAYER_ORDER) == ["company", "employee", "owner", "unpaid"]
    assert len(PAYER_ORDER) == 4

  def test_the_owner_fallback_label_is_the_one_hem_groups_on(self) -> None:
    assert OWNER_FALLBACK_NAME == "Ägare"
