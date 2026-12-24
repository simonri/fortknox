"""Port of src/lib/salary/payment/__tests__/instruction-bank.test.ts (15 cases). Made-up account digits: only the bank
code (characters 5-7) matters."""

import pytest
from api.salary.payment.instruction_bank import salary_instruction_bank, salary_instruction_bank_from_iban

SEB = "SE45 5000 0000 0583 9825 7466"
DANSKE = "SE12 1200 0000 0000 0000 0001"


class TestSalaryInstructionBankFromIban:
  def test_names_seb_from_bank_code_500_spaces_and_case_as_typed(self) -> None:
    """crm#1391: a SEB company that never picked its bank still meets SEB's instructions first."""
    assert salary_instruction_bank_from_iban(SEB) == "seb"
    assert salary_instruction_bank_from_iban("se4550000000058398257466") == "seb"

  @pytest.mark.parametrize(
    ("iban", "bank"),
    [
      ("SE12 8000 0000 0000 0000 0001", "swedbank"),
      ("SE12 6000 0000 0000 0000 0001", "handelsbanken"),
      ("SE12 3000 0000 0000 0000 0001", "nordea"),
      ("SE12 9500 0000 0000 0000 0001", "nordea"),
    ],
  )
  def test_names_the_bank_of_the_code(self, iban: str, bank: str) -> None:
    assert salary_instruction_bank_from_iban(iban) == bank

  @pytest.mark.parametrize(
    "iban",
    [
      pytest.param(DANSKE, id="a bank without instructions (Danske Bank)"),
      pytest.param("SE12 9990 0000 0000 0000 0001", id="an unknown bank code"),
      pytest.param("DE89 3704 0044 0532 0130 00", id="a foreign IBAN"),
      pytest.param("SE12 5000 0000 0000", id="a short Swedish IBAN"),
      pytest.param("", id="an empty value"),
      pytest.param(None, id="null and undefined"),
    ],
  )
  def test_answers_none(self, iban: str | None) -> None:
    assert salary_instruction_bank_from_iban(iban) is None


class TestSalaryInstructionBank:
  """crm#1483: the instructions follow the bank the file pays from; the stored salary_default_bank is only the fallback."""

  def test_opens_the_paying_accounts_bank_first_whatever_the_company_once_picked(self) -> None:
    assert salary_instruction_bank(SEB, "swedbank") == "seb"
    assert salary_instruction_bank("SE12 6000 0000 0000 0000 0001", None) == "handelsbanken"

  def test_falls_back_to_the_stored_pick_when_the_paying_bank_has_no_instructions_or_there_is_no_iban(self) -> None:
    assert salary_instruction_bank(DANSKE, "nordea") == "nordea"
    assert salary_instruction_bank(None, "swedbank") == "swedbank"

  def test_answers_none_for_other_an_unknown_value_or_nothing_stored(self) -> None:
    assert salary_instruction_bank(DANSKE, "other") is None
    assert salary_instruction_bank(None, "lunar") is None
    assert salary_instruction_bank(None, None) is None
