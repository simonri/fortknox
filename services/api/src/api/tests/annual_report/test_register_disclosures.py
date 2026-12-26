"""src/lib/bokslut/arsredovisning/__tests__/register-disclosures.test.ts: the manual text, else what the registers say."""

import re

from api.annual_report.register_disclosures import ManualDisclosureTexts, RegisterDisclosureTexts, effective_disclosure_texts, register_override_warnings

REGISTERS: RegisterDisclosureTexts = {
  "securities_pledged": "Företagsinteckningar 500 000 kr.",
  "contingent_liabilities": "Borgensförbindelser 300 000 kr.",
  "parent_company": {"name": "Ägarbolaget AB", "org_number": "559000-0000", "city": "Stockholm"},
}

EMPTY: ManualDisclosureTexts = {
  "securities_pledged": None,
  "contingent_liabilities": None,
  "parent_company_name": None,
  "parent_company_org_number": None,
  "parent_company_city": None,
}


class TestEffectiveDisclosureTexts:
  def test_reads_the_narrative_alone_when_no_register_says_anything(self) -> None:
    assert effective_disclosure_texts({**EMPTY, "securities_pledged": " Pant 1 kr. "}, None) == {**EMPTY, "securities_pledged": "Pant 1 kr."}
    assert effective_disclosure_texts(None, None) == EMPTY

  def test_uses_the_registers_when_the_narrative_is_empty_or_blank(self) -> None:
    assert effective_disclosure_texts({**EMPTY, "securities_pledged": "   "}, REGISTERS) == {
      "securities_pledged": "Företagsinteckningar 500 000 kr.",
      "contingent_liabilities": "Borgensförbindelser 300 000 kr.",
      "parent_company_name": "Ägarbolaget AB",
      "parent_company_org_number": "559000-0000",
      "parent_company_city": "Stockholm",
    }

  def test_keeps_the_manual_text_as_an_override_the_parent_as_one_unit(self) -> None:
    manual = {
      "securities_pledged": "Inga.",
      "contingent_liabilities": None,
      "parent_company_name": "Annan Ägare AB",
      "parent_company_org_number": None,
      "parent_company_city": "Göteborg",
    }
    assert effective_disclosure_texts(manual, REGISTERS) == {**manual, "contingent_liabilities": "Borgensförbindelser 300 000 kr."}


class TestRegisterOverrideWarnings:
  def test_warns_when_a_manual_text_differs_from_what_the_register_says(self) -> None:
    warnings = register_override_warnings({**EMPTY, "securities_pledged": "Inga.", "parent_company_name": "Annan Ägare AB"}, REGISTERS)
    assert len(warnings) == 2
    assert re.match("Ställda säkerheter: den manuella texten", warnings[0])
    assert re.match("Moderföretag:", warnings[1])

  def test_stays_silent_without_registers_or_when_the_texts_agree(self) -> None:
    assert register_override_warnings({**EMPTY, "securities_pledged": "Inga."}, None) == []
    assert register_override_warnings({**EMPTY, "securities_pledged": "Företagsinteckningar 500 000 kr."}, REGISTERS) == []
