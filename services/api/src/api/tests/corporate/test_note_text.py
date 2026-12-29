"""Port of src/lib/commitments/__tests__/note-text.test.ts (10)."""

from typing import Any

from api.corporate.commitments.note_text import format_note_kr as kr
from api.corporate.commitments.note_text import parent_on, register_note_texts, security_note_texts

BALANCE = "2026-12-31"


def row(kind: str, amount: Any, **given: Any) -> dict[str, Any]:
  return {"kind": kind, "amount": amount, "for_group_company": False, "valid_from": None, "valid_to": None, **given}


def link(**given: Any) -> dict[str, Any]:
  return {
    "relation": "parent",
    "counterparty_name": "Ägarbolaget AB",
    "counterparty_org_number": "559000-0000",
    "counterparty_registered_office": "Stockholm",
    "ownership_percent": 100,
    "valid_from": None,
    "valid_to": None,
    **given,
  }


class TestSecurityNoteTexts:
  def test_says_nothing_when_nothing_is_registered_so_the_note_keeps_its_inga(self) -> None:
    assert security_note_texts([], BALANCE) == {"securities_pledged": None, "contingent_liabilities": None}

  def test_states_each_k2_type_of_stalld_sakerhet_with_its_total_and_the_sum_when_there_are_several(self) -> None:
    texts = security_note_texts(
      [
        row("foretagsinteckning", 500000),
        row("foretagsinteckning", "250000.00"),
        row("fastighetsinteckning", 1200000),
        row("aganderattsforbehall", 85000.4),
      ],
      BALANCE,
    )
    assert texts["securities_pledged"] == (
      f"Företagsinteckningar {kr(750000)} kr. Fastighetsinteckningar {kr(1200000)} kr. "
      + f"Tillgångar med äganderättsförbehåll {kr(85000)} kr. Summa ställda säkerheter {kr(2035000.4)} kr."
    )
    assert texts["contingent_liabilities"] is None

  def test_always_states_borgen_and_what_was_given_for_group_companies_apart(self) -> None:
    texts = security_note_texts([row("borgen", 300000, for_group_company=True), row("other_contingency", 50000)], BALANCE)
    assert texts["contingent_liabilities"] == (
      f"Borgensförbindelser {kr(300000)} kr. Övriga eventualförpliktelser {kr(50000)} kr. "
      + f"Summa eventualförpliktelser {kr(350000)} kr. Varav till förmån för koncernföretag {kr(300000)} kr."
    )
    assert texts["securities_pledged"] is None

  def test_counts_only_what_holds_on_the_balance_date(self) -> None:
    texts = security_note_texts(
      [
        row("belanad_fordran", 10000, valid_to="2026-06-30"),
        row("other_security", 20000, valid_from="2027-01-01"),
        row("other_security", 30000, valid_from="2026-01-01", valid_to=BALANCE),
      ],
      BALANCE,
    )
    assert texts["securities_pledged"] == f"Andra ställda säkerheter {kr(30000)} kr."

  def test_prints_whole_kronor_with_swedish_digit_grouping(self) -> None:
    assert kr(1234567.6) == "1\u00a0234\u00a0568"


class TestParentOn:
  def test_answers_the_parent_that_holds_on_the_balance_date_with_org_number_and_sate(self) -> None:
    assert parent_on([link()], BALANCE) == {"name": "Ägarbolaget AB", "org_number": "559000-0000", "city": "Stockholm"}

  def test_ignores_subsidiaries_ended_parents_and_parents_not_yet_in_place(self) -> None:
    assert parent_on([link(relation="subsidiary"), link(valid_to="2026-06-30"), link(valid_from="2027-01-01")], BALANCE) is None

  def test_takes_the_larger_holding_when_two_parents_hold(self) -> None:
    parent = parent_on([link(counterparty_name="Liten AB", ownership_percent=40), link(counterparty_name="Stor AB", ownership_percent="60.0000")], BALANCE)
    assert parent is not None
    assert parent["name"] == "Stor AB"

  def test_leaves_blank_details_out(self) -> None:
    parent = parent_on([link(counterparty_org_number=" ", counterparty_registered_office=None)], BALANCE)
    assert parent == {"name": "Ägarbolaget AB", "org_number": None, "city": None}


class TestRegisterNoteTexts:
  def test_combines_the_security_texts_and_the_parent(self) -> None:
    texts = register_note_texts([row("borgen", 1000)], [], BALANCE)
    assert texts == {"securities_pledged": None, "contingent_liabilities": f"Borgensförbindelser {kr(1000)} kr.", "parent_company": None}
