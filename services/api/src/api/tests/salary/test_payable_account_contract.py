"""Port of src/lib/salary/payment/__tests__/payable-account-contract.test.ts (4 cases, the shape table one
parametrized case per shape): one definition of a payable account across entry and payout.

A clearing/account pair accepted at entry (employee form, server schema, supplier payee resolver) must be one that
every payment-file generator carries, and a pair no generator can carry must be refused at entry. This walks a table
of shapes through every surface. Every number in it is invented.
"""

import re
from functools import partial
from typing import Any

import pytest
from api.salary.payment.bank_account import PayeeAccountError, resolve_domestic_bank_account, validate_employee_bank_account
from api.salary.payment.bg_lb_generator import generate_bg_lb
from api.salary.payment.pain001_generator import generate_pain001
from api.transactions.payments.pain001_supplier import generate_supplier_pain001
from api.transactions.payments.supplier_payee import resolve_supplier_payee

PAYEE_NAME = "Sara Svensson"

LB_COMPANY: Any = {"name": "Testbolaget AB", "senderBankgiro": "123-4567"}
LB_OPTIONS: Any = {"paymentDate": "2026-09-25", "periodLabel": "2026-09"}
PAIN_COMPANY: Any = {"name": "Testbolaget AB", "orgNumber": "556677-8899", "iban": "SE3550000000054910000003", "bic": "ESSESESS"}
PAIN_OPTIONS: Any = {"messageId": "TEST-5566778899-2026-09", "paymentDate": "2026-09-25", "periodLabel": "2026-09"}
# A debtor bank that reads the clearing inside the BBAN (creditor_account).
FULL_BBAN_BANK = {"iban": "SE7212000000012200111878", "bic": "DABASESX"}
SUPPLIER_DEBTOR = {"name": "Testbolaget AB", "org_number": "556677-8899", "iban": "SE3550000000054910000003", "bic": "ESSESESS"}
SUPPLIER_OPTIONS = {"message_id": "TEST-5566778899-B1", "created_at": "2026-09-21T08:00:00.000Z"}


def run_bg_lb(clearing: str, account: str) -> dict[str, Any]:
  return generate_bg_lb(
    LB_COMPANY, [{"name": PAYEE_NAME, "clearingNumber": clearing, "bankAccountNumber": account, "payeeNumber": 1, "netSalary": 25000}], LB_OPTIONS
  )


def run_salary_pain001(clearing: str, account: str, **bank: str) -> str:
  return generate_pain001(
    {**PAIN_COMPANY, **bank}, [{"name": PAYEE_NAME, "clearingNumber": clearing, "bankAccountNumber": account, "netSalary": 25000}], PAIN_OPTIONS
  )


def run_supplier_pain001(clearing: str, account: str, **bank: str) -> str:
  return generate_supplier_pain001(
    {**SUPPLIER_DEBTOR, **bank},
    [
      {
        "payee": {"type": "bank_account", "clearing": clearing, "account": account},
        "payee_name": PAYEE_NAME,
        "payee_city": "Lund",
        "amount": 25000,
        "payment_date": "2026-09-25",
        "reference": {"type": "invoice_number", "value": "F-1001"},
      }
    ],
    SUPPLIER_OPTIONS,
  )


GENERATORS = (
  ("Bankgirot LB (salary)", run_bg_lb),
  ("pain.001 (salary)", run_salary_pain001),
  ("pain.001 (supplier)", run_supplier_pain001),
  ("pain.001 (salary, full BBAN)", partial(run_salary_pain001, **FULL_BBAN_BANK)),
  ("pain.001 (supplier, full BBAN)", partial(run_supplier_pain001, **FULL_BBAN_BANK)),
)


def caught(fn: Any) -> BaseException | None:
  try:
    fn()
  except Exception as err:
    return err
  return None


def _digits(value: str) -> str:
  return re.sub(r"[^0-9]", "", value)


def expect_no_numbers_in(message: str, clearing: str, account: str) -> None:
  """Digits of a payee's clearing/account must never reach an error text."""
  if len(_digits(account)) >= 4:
    assert _digits(account) not in message
  if len(_digits(clearing)) >= 4:
    assert _digits(clearing) not in message
  assert not re.search(r"\d{4,}", message.replace("ISO 20022", ""))


def expect_full_bban(xml: str, clearing: str, resolved: dict[str, Any]) -> None:
  """The same parts, joined: clearing + account, or for an 8xxx clearing the 15 digits 8CCCC + zero-filled account (the
  fifth digit the resolver carried in front of the account, or the check digit of a 4-digit 8xxx)."""
  clearing4, account_digits = resolved["clearing4"], resolved["account_digits"]
  assert f"<MmbId>{clearing4}</MmbId>" in xml
  match = re.search(r"<CdtrAcct>\s*<Id>\s*<Othr>\s*<Id>(\d+)</Id>", xml)
  assert match is not None
  bban = match[1]
  if not clearing4.startswith("8"):
    assert bban == f"{clearing4}{account_digits}"
    return
  assert re.fullmatch(r"8\d{14}", bban)
  assert bban[:4] == clearing4
  # The account itself, zero-filled to ten digits after the 5-digit clearing.
  account_only = account_digits[1:] if len(_digits(clearing)) == 5 else account_digits
  assert bban[5:] == account_only.rjust(10, "0")


# Clearings: ordinary 4-digit ranges, a 4-digit 8xxx, 5-digit 8xxxx, and the malformed ones. Accounts: every length
# from 1 to 13, plus the 11-digit form that repeats a 4-digit clearing, plus separators and a stray letter.
CLEARINGS = ["6000", "3300", "1708", "5037", "9960", "8327", "83279", "81059", "8327-9", "123", "12345", "90001", ""]
ACCOUNT_DIGITS = "9612345678012"

SHAPES: list[tuple[str, str]] = []
for _clearing in CLEARINGS:
  for _length in range(1, len(ACCOUNT_DIGITS) + 1):
    SHAPES.append((_clearing, ACCOUNT_DIGITS[:_length]))
  SHAPES.append((_clearing, f"{_digits(_clearing)[:4]}2042825"))
  SHAPES.append((_clearing, "961 234-5"))
  SHAPES.append((_clearing, "96a2345"))
  SHAPES.append((_clearing, ""))


def _label(shape: tuple[str, str]) -> str:
  clearing, account = shape
  return f'clearing "{clearing}" ({len(_digits(clearing))}) + account of {len(_digits(account))} digits "{account}"'


class TestPayableAccountContract:
  def test_covers_both_accepted_and_refused_shapes(self) -> None:
    accepted = [s for s in SHAPES if resolve_domestic_bank_account(*s)["ok"]]
    assert len(accepted) > 40
    assert len(SHAPES) - len(accepted) > 40
    # The support-ticket shape (5-digit clearing, 10-digit account) is in the table.
    assert any(len(_digits(c)) == 5 and len(_digits(a)) == 10 for c, a in accepted)

  @pytest.mark.parametrize("shape", SHAPES, ids=[_label(s) for s in SHAPES])
  def test_shape(self, shape: tuple[str, str]) -> None:
    clearing, account = shape
    resolved = resolve_domestic_bank_account(clearing, account)

    # Entry: the employee form / server schema and the supplier payee resolver accept exactly what resolves.
    if clearing != "" and account != "":
      assert (len(validate_employee_bank_account(clearing, account)) == 0) is resolved["ok"]
    if _digits(clearing) != "" or _digits(account) != "":
      payee = resolve_supplier_payee({"bankgiro": None, "plusgiro": None, "bank_account": None, "clearing_number": clearing, "account_number": account})
      # The supplier resolver strips non-digits before judging, so compare on the digits it sees.
      seen = resolve_domestic_bank_account(_digits(clearing), _digits(account))
      assert payee["ok"] is seen["ok"]

    for label, generator in GENERATORS:
      error = caught(lambda generator=generator: generator(clearing, account))
      if not resolved["ok"]:
        # Refused at entry: refused by every generator, by name, no numbers.
        assert isinstance(error, PayeeAccountError), label
        assert error.problem == resolved["problem"]
        assert PAYEE_NAME in str(error)
        expect_no_numbers_in(str(error), clearing, account)
        continue
      # Accepted at entry implies the generator carries it.
      assert error is None, label

    if not resolved["ok"]:
      return

    for xml in (run_salary_pain001(clearing, account), run_supplier_pain001(clearing, account)):
      assert f"<MmbId>{resolved['clearing4']}</MmbId>" in xml
      assert f"<Id>{resolved['account_digits']}</Id>" in xml

    expect_full_bban(run_salary_pain001(clearing, account, **FULL_BBAN_BANK), clearing, resolved)

    # The LB file: TK40 carries the 4-digit clearing and the account in the 12-wide field, the TK14 after it the
    # amount.
    lines = [line for line in run_bg_lb(clearing, account)["content"].split("\r\n") if line]
    for line in lines:
      assert len(line) == 80
    assert lines[1][:2] == "40"
    assert lines[1][12:16] == resolved["clearing4"]
    assert lines[1][16:28] == resolved["account_digits"].rjust(12, "0")
    assert lines[2][:2] == "14"

  @pytest.mark.needs_stub("api.transactions.payments.pain001_supplier at f55bc8614 (banking.delta.10)")
  @pytest.mark.parametrize("shape", [s for s in SHAPES if resolve_domestic_bank_account(*s)["ok"]], ids=_label)
  def test_the_supplier_file_carries_the_full_bban_too(self, shape: tuple[str, str]) -> None:
    clearing, account = shape
    expect_full_bban(run_supplier_pain001(clearing, account, **FULL_BBAN_BANK), clearing, resolve_domestic_bank_account(clearing, account))


class TestSupportTicket:
  """crm#174, reproduced with an invented number: a Swedbank employee with a 5-digit clearing ending in 9 and a
  10-digit account beginning 96. The account field needs "996..." in 11 positions."""

  CLEARING = "83279"
  ACCOUNT = "9612345678"

  def test_is_carried_by_the_lb_file(self) -> None:
    assert validate_employee_bank_account(self.CLEARING, self.ACCOUNT) == []
    result = run_bg_lb(self.CLEARING, self.ACCOUNT)
    lines = [line for line in result["content"].split("\r\n") if line]
    assert [line[:2] for line in lines] == ["11", "40", "14", "29"]
    assert lines[1][12:16] == "8327"
    assert lines[1][16:28] == "099612345678"
    assert result["recordCount"] == 1

  def test_is_paid_by_the_pain001_file(self) -> None:
    xml = run_salary_pain001(self.CLEARING, self.ACCOUNT)
    assert "<MmbId>8327</MmbId>" in xml
    assert "<Id>99612345678</Id>" in xml

  def test_pays_every_employee_on_the_run_in_one_lb_file(self) -> None:
    result = generate_bg_lb(
      LB_COMPANY,
      [
        {"name": "Bo Ek", "clearingNumber": "83271", "bankAccountNumber": "123456789", "payeeNumber": 1, "netSalary": 1000},
        {"name": PAYEE_NAME, "clearingNumber": self.CLEARING, "bankAccountNumber": self.ACCOUNT, "payeeNumber": 2, "netSalary": 1000},
      ],
      LB_OPTIONS,
    )
    assert result["recordCount"] == 2
