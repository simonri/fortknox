"""Port of src/lib/salary/payment/__tests__/bank-list.test.ts (11 cases): the banklista, the payee lines
build_salary_payment_file returns beside the file. The generators are real, so every assertion reads the file itself
back and checks the list against it: same payments, same order, same amounts, same references, and a total equal to
the file's control sum.

The TS queued the builder's reads; here the run, company, settings and roster are rows (three payees: one with a
manual tax override, one on a 5-digit Swedbank clearing, one at zero net that stays out of both the file and the
list), and "nothing archived, nothing stamped" is read back from the database.
"""

import re
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.salary.payment.bank_list import build_salary_bank_list, salary_bank_list_file_name
from api.salary.payment.build_payment_file import build_salary_payment_file
from api.tests.salary.conftest import count, insert_cash_account, insert_employee, insert_run, insert_run_employee, row
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SETTINGS: dict[str, Any] = {
  "company_name": "Testbolaget AB",
  "iban": "SE4550000000058398257466",
  "bic": "HANDSESS",
  "bankgiro": "5050-1055",
  "preferred_payment_format": "pain001",
}


async def world(session: AsyncSession, company: UUID, user: User, *, status: str = "approved") -> UUID:
  await session.execute(text("UPDATE companies SET name = 'Testbolaget AB', org_number = '556000-0000' WHERE id = :c"), {"c": company})
  assignments = ", ".join(f"{k} = :{k}" for k in SETTINGS)
  await session.execute(text(f"UPDATE company_settings SET {assignments} WHERE company_id = :c"), {**SETTINGS, "c": company})
  await insert_cash_account(session, company)
  run_id = await insert_run(session, company, user.id, period_month=4, payment_date="2026-04-24", status=status)
  payees: list[tuple[str, float, str, str, int, dict[str, Any]]] = [
    ("Anna", 20000.5, "6000", "123456789", 1, {}),
    ("Bo", 18250.25, "83279", "1234567890", 2, {"tax_withheld_override": 5500, "override_reason": "Jämkning"}),
    ("Cia", 0, "", "", 3, {}),
  ]
  for first, net, clearing, account, spec, extra in payees:
    employee_id = await insert_employee(
      session,
      company,
      user.id,
      personnummer=f"19020304{spec:04d}",
      first_name=first,
      last_name="Test",
      clearing_number=clearing,
      bank_account_number=account,
      specification_number=spec,
    )
    await insert_run_employee(session, company, run_id, employee_id, net_salary=net, tax_withheld=6000, **extra)
  return run_id


async def build(session: AsyncSession, company: UUID, user: User, run_id: UUID, file_format: str, dry_run: bool = True) -> dict[str, Any]:
  result = await build_salary_payment_file(session, company_id=company, run_id=str(run_id), user_id=user.id, file_format=file_format, dry_run=dry_run)  # type: ignore[arg-type]
  assert result["ok"] is True, result.get("code")
  return result


def total(amounts: list[Decimal]) -> Decimal:
  return sum(amounts, Decimal(0))


class TestPain001:
  async def test_lists_exactly_the_credit_transfers_in_the_file_in_file_order(self, session: AsyncSession, user: User, company: UUID) -> None:
    file = await build(session, company, user, await world(session, company, user), "pain001")
    txs = [
      {"reference": m.group(1), "amount": Decimal(m.group(2))}
      for m in re.finditer(r'<EndToEndId>([^<]+)</EndToEndId>[\s\S]*?<InstdAmt Ccy="SEK">([\d.]+)</InstdAmt>', file["content"])
    ]
    assert len(txs) == 2
    assert [{"reference": p["reference"], "amount": p["amount"]} for p in file["payees"]] == txs
    assert [p["name"] for p in file["payees"]] == ["Anna Test", "Bo Test"]
    # The override lowers tax by 500, so Bo is paid 500 more than net_salary.
    assert file["payees"][1]["amount"] == Decimal("18750.25")

  async def test_has_a_total_equal_to_the_file_control_sum_and_to_the_sum_of_its_lines(self, session: AsyncSession, user: User, company: UUID) -> None:
    file = await build(session, company, user, await world(session, company, user), "pain001")
    ctrl_sums = [Decimal(m) for m in re.findall(r"<CtrlSum>([\d.]+)</CtrlSum>", file["content"])]
    assert ctrl_sums == [file["totalAmount"], file["totalAmount"]]
    assert file["totalAmount"] == total([p["amount"] for p in file["payees"]])
    assert file["totalAmount"] == Decimal("38750.75")
    assert file["employeeCount"] == len(file["payees"])

  async def test_names_the_payer_as_the_file_does_and_the_cash_account_it_pays_from(self, session: AsyncSession, user: User, company: UUID) -> None:
    file = await build(session, company, user, await world(session, company, user), "pain001")
    primary = (await session.execute(text("SELECT id FROM cash_accounts WHERE company_id = :c"), {"c": company})).scalar_one()
    assert file["payer"] == {
      "name": "Testbolaget AB",
      "orgNumber": "556000-0000",
      "account": "SE4550000000058398257466",
      "cashAccount": {"cash_account_id": str(primary), "name": "Företagskonto (SEK)", "ledger_account": "1930", "iban_last4": "7466"},
    }
    assert f"<IBAN>{file['payer']['account']}</IBAN>" in file["content"]


class TestBankgirotLb:
  async def test_lists_exactly_the_tk14_payments_with_the_utbetalningsnummer_of_their_pair(self, session: AsyncSession, user: User, company: UUID) -> None:
    file = await build(session, company, user, await world(session, company, user), "bg_lb")
    records = [r for r in file["content"].split("\r\n") if r]
    payments = [{"reference": r[2:12].lstrip("0"), "amount": Decimal(int(r[37:49])) / 100} for r in records if r.startswith("14")]
    account_records = [r[6:12] for r in records if r.startswith("40")]
    assert len(payments) == 2
    assert [{"reference": p["reference"].lstrip("0"), "amount": p["amount"]} for p in file["payees"]] == payments
    assert [p["reference"] for p in file["payees"]] == account_records

  async def test_has_a_total_equal_to_the_tk29_total_and_payment_count(self, session: AsyncSession, user: User, company: UUID) -> None:
    file = await build(session, company, user, await world(session, company, user), "bg_lb")
    tk29 = next(r for r in file["content"].split("\r\n") if r.startswith("29"))
    assert int(tk29[12:20]) == len(file["payees"])
    assert Decimal(int(tk29[20:32])) / 100 == file["totalAmount"]
    assert file["totalAmount"] == total([p["amount"] for p in file["payees"]])

  async def test_names_the_sender_bankgiro_as_the_payer_account(self, session: AsyncSession, user: User, company: UUID) -> None:
    file = await build(session, company, user, await world(session, company, user), "bg_lb")
    assert file["payer"]["account"] == "5050-1055"
    # An LB file is sent from the bankgiro, not from a cash account's IBAN.
    assert file["payer"]["cashAccount"] is None


class TestMaskingAndTheLiveCall:
  async def test_masks_every_account_to_the_clearing_and_the_last_four_digits(self, session: AsyncSession, user: User, company: UUID) -> None:
    file = await build(session, company, user, await world(session, company, user), "pain001")
    assert [p["maskedAccount"] for p in file["payees"]] == ["6000-****6789", "83279-****7890"]
    for p in file["payees"]:
      assert "123456789" not in p["maskedAccount"]
      assert "1234567890" not in p["maskedAccount"]

  async def test_carries_the_same_lines_on_the_live_archived_call_as_on_the_dry_run(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await world(session, company, user)
    dry = await build(session, company, user, run_id, "pain001", dry_run=True)
    live = await build(session, company, user, run_id, "pain001", dry_run=False)
    assert live["paymentFileId"] is not None
    assert live["payees"] == dry["payees"]
    assert live["totalAmount"] == dry["totalAmount"]


class TestBuildSalaryBankList:
  async def test_is_the_builder_dry_run_without_the_file_nothing_archived_nothing_stamped(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await world(session, company, user)
    result = await build_salary_bank_list(session, company_id=company, run_id=str(run_id), user_id=user.id, file_format="bg_lb")
    assert result["ok"] is True
    bank_list = result["list"]
    assert "content" not in bank_list
    assert bank_list["format"] == "bg_lb"
    assert len(bank_list["payees"]) == 2
    assert await count(session, "SELECT count(*) FROM salary_payment_files WHERE salary_run_id = :r", r=run_id) == 0
    assert (await row(session, "salary_runs", run_id))["payment_file_format"] is None
    assert salary_bank_list_file_name(bank_list) == "banklista_lon_2026-04_bg_lb.pdf"

  async def test_lists_a_correction_run_s_differences_and_carries_what_it_corrects_and_whom_it_overpaid(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    original = await world(session, company, user, status="corrected")
    paid = await session.execute(
      text("SELECT e.first_name, sre.employee_id FROM salary_run_employees sre JOIN employees e ON e.id = sre.employee_id WHERE salary_run_id = :r"),
      {"r": original},
    )
    ids = {employee.first_name: employee.employee_id for employee in paid}
    run_id = await insert_run(
      session, company, user.id, period_month=4, payment_date="2026-04-24", status="approved", is_correction=True, corrects_run_id=original
    )
    # Anna up 1 000; Bo's override is gone, so his payout drops by 500.
    for name, net in (("Anna", 21000.5), ("Bo", 18250.25), ("Cia", 0)):
      await insert_run_employee(session, company, run_id, ids[name], net_salary=net, tax_withheld=6000)
    result = await build_salary_bank_list(session, company_id=company, run_id=str(run_id), user_id=user.id, file_format="pain001")
    assert result["ok"] is True
    assert [(p["name"], p["amount"]) for p in result["list"]["payees"]] == [("Anna Test", 1000)]
    assert result["list"]["totalAmount"] == 1000
    assert result["list"]["correction"] == {
      "correctsRunId": str(original),
      "overpaid": [{"employee_id": str(ids["Bo"]), "name": "Bo Test", "amount": 500}],
    }

  async def test_passes_a_builder_refusal_through_unchanged(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await world(session, company, user, status="draft")
    result = await build_salary_bank_list(session, company_id=company, run_id=str(run_id), user_id=user.id)
    assert (result["ok"], result["code"]) == (False, "RUN_NOT_READY")
