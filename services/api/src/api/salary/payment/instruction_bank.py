"""The bank whose upload instructions the salary payment file panel opens first (port of
src/lib/salary/payment/instruction-bank.ts, ported early by salary.api.11): the bank of the account the file pays from
(api.transactions.payments.paying_account), since that is the bank the file is uploaded to.
company_settings.salary_default_bank, the company's own pick, is only the fallback for an account whose bank has no
instructions here (crm#1483: the pick could name another bank than the one the file paid from).

A Swedish IBAN carries the bank's three-digit code right after the check digits, the start of its clearing series, so
the clearing table the payment file already trusts for the debtor BIC names the bank. No IBAN, a foreign IBAN or a bank
outside the four with instructions answers None.
"""

from typing import Literal

from api.common.js_regex import js_re
from api.salary.payment.bank_account import lookup_bic_by_clearing

type SalaryInstructionBank = Literal["swedbank", "seb", "handelsbanken", "nordea"]

_BANK_BY_BIC: dict[str, SalaryInstructionBank] = {"SWEDSESS": "swedbank", "ESSESESS": "seb", "HANDSESS": "handelsbanken", "NDEASESS": "nordea"}

_WS = js_re(r"\s")
_SWEDISH_IBAN = js_re(r"^SE\d{22}$")


def salary_instruction_bank_from_iban(iban: str | None) -> SalaryInstructionBank | None:
  """The instruction bank a company IBAN names, or None when it names none of the four."""
  normalized = _WS.sub("", iban or "").upper()
  if not _SWEDISH_IBAN.search(normalized):
    return None
  bic = lookup_bic_by_clearing(f"{normalized[4:7]}0")
  return _BANK_BY_BIC.get(bic) if bic else None


def salary_instruction_bank(paying_iban: str | None, stored_bank: str | None) -> SalaryInstructionBank | None:
  """The instruction bank for a payment file paid from `paying_iban`: that account's bank, else the stored
  salary_default_bank when it is one of the four ('other' and None answer None)."""
  return salary_instruction_bank_from_iban(paying_iban) or next((bank for bank in _BANK_BY_BIC.values() if bank == stored_bank), None)
