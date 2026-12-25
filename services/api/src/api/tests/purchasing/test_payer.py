"""Port of src/lib/expenses/__tests__/payer.test.ts (purchasing.api.04) over api.expenses.payer."""

from typing import Any

from api.expenses.payer import (
  OWNER_FALLBACK_NAME,
  PAYER_ORDER,
  is_person_payer,
  last_owner_claimant_name,
  owner_fallback_name,
  resolve_expense_liability_account,
)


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


def _owner(claimant_name: str | None, created_at: str | None) -> dict[str, Any]:
  return {"employee_id": None, "claimant_name": claimant_name, "created_at": created_at}


class TestLastOwnerClaimantName:
  """PH 101: "Jag, privat" remembers the name."""

  def test_is_the_name_the_most_recently_registered_owner_claim_was_typed_under_trimmed(self) -> None:
    claims = [
      _owner("Anna", "2026-10-01T10:00:00+00:00"),
      _owner("  Kim  ", "2026-10-21T21:56:14.096565+00:00"),
      _owner("Anna", "2026-10-20T08:00:00+00:00"),
    ]
    assert last_owner_claimant_name(claims) == "Kim"

  def test_skips_an_employees_claim_the_name_belongs_to_the_employee_row(self) -> None:
    claims = [
      _owner("Kim", "2026-10-01T10:00:00+00:00"),
      {"employee_id": "emp-1", "claimant_name": "Sam Anställd", "created_at": "2026-10-22T10:00:00+00:00"},
    ]
    assert last_owner_claimant_name(claims) == "Kim"

  def test_skips_a_claim_left_on_the_fallback_label_so_the_typed_name_wins_over_agare(self) -> None:
    claims = [
      _owner("Kim", "2026-10-21T21:47:06+00:00"),
      _owner("Ägare", "2026-10-21T21:53:53+00:00"),
      _owner("medlem", "2026-10-21T21:54:00+00:00"),
      _owner("Owner", "2026-10-21T21:55:00+00:00"),
    ]
    assert last_owner_claimant_name(claims) == "Kim"

  def test_is_none_without_a_typed_owner_name_so_the_field_stays_empty_with_the_fallback_as_placeholder(self) -> None:
    assert last_owner_claimant_name([]) is None
    assert last_owner_claimant_name([_owner("Ägare", "2026-10-21T21:53:53+00:00"), _owner("   ", None), _owner(None, None)]) is None

  def test_still_answers_when_a_row_has_no_readable_date(self) -> None:
    assert last_owner_claimant_name([_owner("Kim", None)]) == "Kim"
    assert last_owner_claimant_name([_owner("Kim", "not a date"), _owner("Anna", "2026-10-01T10:00:00+00:00")]) == "Anna"
