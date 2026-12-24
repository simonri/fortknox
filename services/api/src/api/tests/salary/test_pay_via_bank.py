"""Port of src/lib/salary/payment/__tests__/pay-via-bank.test.ts (18 cases), on real rows: the drafts are written by the
port of create_salary_payment_orders, not mocked. 2026-10-16 is a Friday; payday is Monday 2026-10-26."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import structlog
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.models.user import User
from api.salary.payment import pay_via_bank
from api.salary.payment.pay_via_bank import prepare_salary_bank_payment, salary_payment_reference
from api.salary.payment.payable import CorrectionChainError
from api.tests.salary.conftest import count, insert_cash_account, insert_employee, insert_row, insert_run, insert_run_employee
from api.tests.tenancy.conftest import make_company
from api.transactions.payments import payments_door
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TODAY = "2026-10-16"

ANNA: dict[str, Any] = {"net_salary": 28291, "tax_withheld": 6709}
# The tax override moves 134 kr back to Bertil: 28 000 is paid.
BERTIL: dict[str, Any] = {"net_salary": 27866, "tax_withheld": 7134, "tax_withheld_override": 7000, "override_reason": "Beslut"}
CECILIA: dict[str, Any] = {"net_salary": 0, "tax_withheld": 0}


class Payroll:
  """Anna, Bertil and Cecilia (no account, nothing to pay) and one connected SEB account, whose connection has no BIC."""

  account: UUID
  anna: UUID
  bertil: UUID
  cecilia: UUID

  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company, self.user = session, company, user
    self.created: list[dict[str, Any]] = []

  async def seed(self) -> None:
    await self.session.execute(text("DELETE FROM cash_accounts WHERE company_id = :c"), {"c": self.company})
    bank = {"company_id": self.company, "user_id": self.user.id, "bank_name": "SEB", "status": "active", "provider": "enable_banking", "psu_type": "business"}
    connection = await insert_row(self.session, "bank_connections", bank)
    self.account = await insert_cash_account(self.session, self.company, iban="SE3550000000054910000003", bank_connection_id=connection)
    self.anna = await self.employee("Anna", "Andersson", "8327-9", "123 456 789-0")
    self.bertil = await self.employee("Bertil", "Berg", "6000", "123456789")
    self.cecilia = await self.employee("Cecilia", "Ceder", None, None)

  async def employee(self, first: str, last: str, clearing: str | None, account: str | None) -> UUID:
    card = {"first_name": first, "last_name": last, "clearing_number": clearing, "bank_account_number": account}
    return await insert_employee(self.session, self.company, self.user.id, personnummer=f"19020304{len(first):04d}", **card)

  async def run(self, roster: dict[UUID, dict[str, Any]], **values: Any) -> UUID:
    run = await insert_run(self.session, self.company, self.user.id, period_month=10, **{"payment_date": "2026-10-26", "status": "approved", **values})
    for employee, figures in roster.items():
      await insert_run_employee(self.session, self.company, run, employee, **figures)
    return run

  async def ordinary(self, **values: Any) -> UUID:
    return await self.run({self.anna: ANNA, self.bertil: BERTIL, self.cecilia: CECILIA}, **values)

  async def corrected(self, roster: dict[UUID, dict[str, Any]], corrects: UUID | None = None) -> UUID:
    link = {} if corrects is None else {"is_correction": True, "corrects_run_id": corrects}
    return await self.run(roster, status="corrected", **link)

  async def correction(self, roster: dict[UUID, dict[str, Any]], corrects: UUID) -> UUID:
    return await self.run(roster, is_correction=True, corrects_run_id=corrects)

  async def order(self, run: UUID, employee: UUID, status: str, clearing: str = "83279", account: str = "1234567890") -> None:
    """A payment order of the run, moved along its lifecycle to `status`."""
    await self.session.execute(
      text(
        "INSERT INTO payment_orders (company_id, user_id, purpose, salary_run_id, employee_id, status, amount, currency, requested_execution_date, "
        + "cash_account_id, debtor_snapshot, payee_type, payee_clearing, payee_account, payee_name, payee_source, payee_check, reference_type, reference, "
        + "idempotency_key) VALUES (:c, :u, 'salary', :r, :e, 'draft', 1, 'SEK', '2026-10-23', :a, '{}', 'bank_account', :clearing, "
        + ":account, 'x', 'employee', 'unchecked', 'message', 'Lön', :key)"
      ),
      {
        "c": self.company,
        "u": self.user.id,
        "r": run,
        "e": employee,
        "a": self.account,
        "clearing": clearing,
        "account": account,
        "key": str(uuid4()),
      },
    )
    where = "WHERE salary_run_id = :r AND employee_id = :e"
    for step in {"draft": [], "approved": ["approved"]}.get(status, ["approved", "submitted", status]):
      await self.session.execute(
        text(f"UPDATE payment_orders SET status = :s, provider = 'open_payments', approved_at = now(), approved_by = :u {where}"),
        {"s": step, "u": self.user.id, "r": run, "e": employee},
      )

  async def prepare(self, run: UUID | str, **options: Any) -> OperationOutcome:
    ctx = OperationContext(session=self.session, company_id=self.company, user_id=self.user.id, log=structlog.get_logger())
    defaults = {"cash_account_id": str(self.account), "execution_date": None, "today": TODAY, "confirmed_unpaid": False, "dry_run": False}
    return await prepare_salary_bank_payment(ctx, salary_run_id=str(run), **{**defaults, **options})

  async def preview(self, run: UUID | str, **options: Any) -> dict[str, Any]:
    outcome = await self.prepare(run, dry_run=True, **options)
    assert outcome.ok and outcome.dry_run, outcome
    assert self.created == []
    assert isinstance(outcome.preview, dict)
    return outcome.preview

  async def refused(self, run: UUID | str, **options: Any) -> tuple[str | None, Any]:
    """The refusal's code and details; nothing was written."""
    before = await self.orders()
    outcome = await self.prepare(run, **options)
    assert not outcome.ok
    assert (self.created, await self.orders()) == ([], before)
    return outcome.code, outcome.details

  async def orders(self) -> int:
    return await count(self.session, "SELECT count(*) FROM payment_orders WHERE company_id = :c", c=self.company)


def paid(preview: dict[str, Any]) -> dict[str, Any]:
  return {payee["employee_id"]: payee["amount"] for payee in preview["payees"]}


@pytest_asyncio.fixture
async def payroll(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> Payroll:
  payroll = Payroll(session, company, user)
  await payroll.seed()
  real = pay_via_bank.create_salary_payment_orders

  async def record(session: AsyncSession, **kwargs: Any) -> dict[str, Any]:
    payroll.created.append(kwargs)
    return await real(session, **kwargs)

  monkeypatch.setattr(pay_via_bank, "create_salary_payment_orders", record)
  return payroll


class TestSalaryPaymentReference:
  async def test_names_the_runs_month(self) -> None:
    assert salary_payment_reference(2026, 3) == "Lön 2026-03"


class TestPrepareSalaryBankPayment:
  async def test_creates_the_drafts_the_banking_day_before_payday_with_the_month_as_message(self, payroll: Payroll) -> None:
    run = await payroll.ordinary()
    result = await payroll.prepare(run)
    assert result.ok, result
    data = result.data
    assert (data["replaced_draft_ids"], data["warnings"], data["total"]) == ([], [], 56291)
    assert [(o["employee_id"], o["amount"], o["status"], o["purpose"], o["reference"], o["requested_execution_date"]) for o in data["orders"]] == [
      (str(payroll.anna), 28291, "draft", "salary", "Lön 2026-10", "2026-10-23"),
      (str(payroll.bertil), 28000, "draft", "salary", "Lön 2026-10", "2026-10-23"),
    ]
    [call] = payroll.created
    snapshot = call.pop("debtor_snapshot")
    assert {key: snapshot[key] for key in ("iban", "bic", "bank_name", "currency")} == {
      "iban": "SE3550000000054910000003",
      "bic": "ESSESESS",
      "bank_name": "SEB",
      "currency": "SEK",
    }
    assert isinstance(call.pop("idempotency_key"), str)
    # Amounts and accounts are the function's to read: the caller sends none.
    assert call == {
      "company_id": payroll.company,
      "salary_run_id": str(run),
      "cash_account_id": str(payroll.account),
      # Friday before Monday's payday.
      "requested_execution_date": "2026-10-23",
      "reference": "Lön 2026-10",
      "confirmed_unpaid": False,
      "user_id": payroll.user.id,
    }

  async def test_previews_every_payout_by_name_with_the_account_masked_leaving_out_a_zero_payout_and_writes_nothing(self, payroll: Payroll) -> None:
    earlier = await payroll.run({payroll.anna: ANNA}, period_year=2025, payment_date="2025-10-24")
    await payroll.order(earlier, payroll.anna, "executed")
    run = await payroll.ordinary()
    before = await payroll.orders()
    preview = await payroll.preview(run)
    expected = {
      "salary_run_id": str(run),
      "period": "2026-10",
      "payment_date": "2026-10-26",
      "requested_execution_date": "2026-10-23",
      "reference": "Lön 2026-10",
      "payees": [
        {"employee_id": str(payroll.anna), "name": "Anna Andersson", "masked_account": "83279-****7890", "amount": 28291, "known_account": True},
        {"employee_id": str(payroll.bertil), "name": "Bertil Berg", "masked_account": "6000-****6789", "amount": 28000, "known_account": False},
      ],
      "total": 56291,
      "zero_payouts": 1,
      "in_payment": 0,
      "replaces_drafts": 0,
      "confirmation_required": None,
      "warnings": [],
    }
    assert {key: preview[key] for key in expected} == expected
    assert await payroll.orders() == before

  async def test_leaves_out_an_employee_whose_payment_is_approved_or_further_and_counts_the_drafts_it_replaces(self, payroll: Payroll) -> None:
    run = await payroll.ordinary()
    await payroll.order(run, payroll.anna, "awaiting_signature")
    await payroll.order(run, payroll.bertil, "draft")
    preview = await payroll.preview(run)
    assert paid(preview) == {str(payroll.bertil): 28000}
    assert (preview["in_payment"], preview["replaces_drafts"], preview["total"]) == (1, 1, 28000)

  async def test_refuses_when_everyone_with_a_payout_is_already_in_payment(self, payroll: Payroll) -> None:
    run = await payroll.ordinary()
    await payroll.order(run, payroll.anna, "executed")
    await payroll.order(run, payroll.bertil, "approved")
    assert await payroll.refused(run) == ("SALARY_RUN_BANK_PAYMENT_NOTHING_TO_PAY", {"in_payment": 2})

  async def test_names_every_employee_without_an_account_and_every_account_the_bank_cannot_pay_to(self, payroll: Payroll) -> None:
    run = await payroll.ordinary()
    card = text("UPDATE employees SET clearing_number = :clearing, bank_account_number = :account WHERE id = :e")
    await payroll.session.execute(card, {"clearing": "8327-9", "account": None, "e": payroll.anna})
    assert await payroll.refused(run) == (
      "SALARY_RUN_BANK_PAYMENT_EMPLOYEE_BANK_MISSING",
      {"employees": [{"employee_id": str(payroll.anna), "name": "Anna Andersson"}]},
    )

    await payroll.session.execute(card, {"clearing": "8327-9", "account": "123 456 789-0", "e": payroll.anna})
    await payroll.session.execute(card, {"clearing": "12", "account": "123456789", "e": payroll.bertil})
    invalid = await payroll.prepare(run)
    assert (invalid.ok, invalid.code) == (False, "SALARY_RUN_BANK_PAYMENT_EMPLOYEE_BANK_INVALID")
    assert isinstance(invalid.details, dict)
    assert [(e["employee_id"], e["name"]) for e in invalid.details["employees"]] == [(str(payroll.bertil), "Bertil Berg")]
    assert "Bertil Berg" in (invalid.message_sv or "")
    assert payroll.created == []

  async def test_refuses_a_run_that_is_not_approved_paid_or_booked(self, payroll: Payroll) -> None:
    code, details = await payroll.refused(await payroll.ordinary(status="review"))
    assert (code, details["current_status"]) == ("SALARY_RUN_BANK_PAYMENT_NOT_READY", "review")
    assert await payroll.refused(str(uuid4())) == ("SALARY_RUN_NOT_FOUND", None)

  async def test_asks_for_the_persons_confirmation_once_a_payment_file_was_made_and_shows_the_question_in_the_preview(self, payroll: Payroll) -> None:
    run = await payroll.ordinary(payment_file_generated_at=datetime(2026, 10, 15, 8, tzinfo=UTC))
    question = {"status": "approved", "payment_file_generated_at": "2026-10-15T08:00:00+00:00"}
    assert await payroll.refused(run) == ("SALARY_RUN_BANK_PAYMENT_CONFIRMATION_REQUIRED", question)
    assert (await payroll.preview(run))["confirmation_required"] == question
    assert (await payroll.prepare(run, confirmed_unpaid=True)).ok
    assert [call["confirmed_unpaid"] for call in payroll.created] == [True]

  @pytest.mark.parametrize("status", ["paid", "booked"])
  async def test_asks_for_the_confirmation_on_a_run_already_marked_paid_or_booked(self, payroll: Payroll, status: str) -> None:
    code, details = await payroll.refused(await payroll.ordinary(status=status))
    assert (code, details["status"]) == ("SALARY_RUN_BANK_PAYMENT_CONFIRMATION_REQUIRED", status)

  async def test_pays_on_the_earliest_banking_day_when_payday_has_passed_and_says_the_money_arrives_after_payday(self, payroll: Payroll) -> None:
    preview = await payroll.preview(await payroll.ordinary(), today="2026-10-26")
    assert (preview["requested_execution_date"], preview["warnings"]) == ("2026-10-27", [{"code": "after_payday", "payday": "2026-10-26"}])

  async def test_moves_a_day_the_bank_does_not_pay_on_to_the_next_banking_day_and_refuses_a_day_in_the_past(self, payroll: Payroll) -> None:
    run = await payroll.ordinary()
    preview = await payroll.preview(run, execution_date="2026-10-24")
    assert (preview["requested_execution_date"], preview["date_moved_from"]) == ("2026-10-26", "2026-10-24")
    assert preview["warnings"] == [
      {"code": "date_moved", "from": "2026-10-24", "to": "2026-10-26"},
      {"code": "after_payday", "payday": "2026-10-26"},
    ]
    assert await payroll.refused(run, execution_date="2026-10-01") == ("VALIDATION_ERROR", {"field": "execution_date", "reason": "in_the_past"})

  async def test_is_unavailable_without_a_payments_provider_and_in_the_sandbox(self, payroll: Payroll, monkeypatch: pytest.MonkeyPatch) -> None:
    async def closed(session: AsyncSession, company_id: Any) -> dict[str, Any]:
      return {"ok": False, "reason": "no_provider"}

    run = await payroll.ordinary()
    with monkeypatch.context() as patched:
      patched.setattr(payments_door, "open_payments_door", closed)
      assert (await payroll.refused(run))[0] == "PAYMENTS_UNAVAILABLE"

    # is_sandbox is set by the system when the company is created and never changed, so the row is made anew.
    await payroll.session.execute(text("SELECT set_config('app.user_id', '', true)"))
    await payroll.session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": payroll.company})
    await payroll.session.execute(
      text("INSERT INTO company_settings (user_id, company_id, company_name, is_sandbox) VALUES (:u, :c, 'Demo AB', true)"),
      {"u": payroll.user.id, "c": payroll.company},
    )
    assert await payroll.refused(run) == ("PAYMENTS_UNAVAILABLE", {"reason": "sandbox"})

  async def test_translates_the_functions_refusals(self, payroll: Payroll, monkeypatch: pytest.MonkeyPatch) -> None:
    async def refuse(session: AsyncSession, **kwargs: Any) -> dict[str, Any]:
      return {"ok": False, "code": "already_in_payment", "details": {}}

    monkeypatch.setattr(pay_via_bank, "create_salary_payment_orders", refuse)
    assert await payroll.refused(await payroll.ordinary()) == ("SALARY_RUN_BANK_PAYMENT_ALREADY_IN_PAYMENT", {"rpc_code": "already_in_payment"})


class TestOnACorrectionRun:
  async def test_pays_each_employee_only_the_difference_a_new_employee_in_full_and_names_no_one_when_nobody_was_overpaid(self, payroll: Payroll) -> None:
    david = await payroll.employee("David", "Dahl", "6000", "987654321")
    # The original paid Anna 28 291 and Bertil 28 000 (his override). The correction raises Anna by 1 200, leaves Bertil
    # as he was and adds David.
    original = await payroll.corrected({payroll.anna: ANNA, payroll.bertil: BERTIL, payroll.cecilia: CECILIA})
    run = await payroll.correction(
      {
        payroll.anna: {**ANNA, "net_salary": 29491},
        payroll.bertil: BERTIL,
        payroll.cecilia: CECILIA,
        david: {"net_salary": 15000, "tax_withheld": 3000},
      },
      original,
    )
    preview = await payroll.preview(run)
    assert [(p["employee_id"], p["amount"]) for p in preview["payees"]] == [(str(payroll.anna), 1200), (str(david), 15000)]
    # Bertil (no difference) and Cecilia (0 kr). A fresh correction is approved and has no file: nothing to confirm.
    assert (preview["total"], preview["zero_payouts"], preview["confirmation_required"]) == (16200, 2, None)
    assert preview["correction"] == {"corrects_run_id": str(original), "overpaid": []}

    # The live call leaves the amounts to the function, which reads the same rule.
    live = await payroll.prepare(run)
    assert live.ok, live
    assert [(o["employee_id"], o["amount"]) for o in live.data["orders"]] == [(str(payroll.anna), 1200), (str(david), 15000)]

  async def test_leaves_out_an_overpaid_employee_and_one_removed_from_the_correction_and_names_both_with_the_amount(self, payroll: Payroll) -> None:
    original = await payroll.corrected({payroll.anna: ANNA, payroll.bertil: BERTIL, payroll.cecilia: CECILIA})
    await payroll.session.execute(
      text("UPDATE employees SET clearing_number = '6000', bank_account_number = '111222333' WHERE id = :e"), {"e": payroll.cecilia}
    )
    # Anna's net drops by 500,25; Bertil is no longer on the run; Cecilia now gets 1 000.
    run = await payroll.correction({payroll.anna: {**ANNA, "net_salary": 27790.75}, payroll.cecilia: {**CECILIA, "net_salary": 1000}}, original)
    preview = await payroll.preview(run)
    assert paid(preview) == {str(payroll.cecilia): 1000}
    assert (preview["total"], preview["zero_payouts"]) == (1000, 0)
    assert preview["correction"] == {
      "corrects_run_id": str(original),
      "overpaid": [
        {"employee_id": str(payroll.anna), "name": "Anna Andersson", "amount": 500.25},
        {"employee_id": str(payroll.bertil), "name": "Bertil Berg", "amount": 28000},
      ],
    }

  async def test_over_a_chain_of_two_corrections_pays_only_what_neither_earlier_run_paid(self, payroll: Payroll) -> None:
    original = await payroll.corrected({payroll.anna: ANNA, payroll.bertil: BERTIL})
    # The first correction raised Anna to 29 000 (paid 709) and lowered Bertil to 27 000 (nothing paid back).
    first = await payroll.corrected({payroll.anna: {**ANNA, "net_salary": 29000}, payroll.bertil: {**BERTIL, "net_salary": 26866}}, original)
    # The second raises Anna to 29 500 and Bertil back to 28 100: he still holds the original 28 000, only 100 is new.
    run = await payroll.correction({payroll.anna: {**ANNA, "net_salary": 29500}, payroll.bertil: {**BERTIL, "net_salary": 27966}}, first)
    preview = await payroll.preview(run)
    assert paid(preview) == {str(payroll.anna): 500, str(payroll.bertil): 100}
    assert (preview["total"], preview["correction"]) == (600, {"corrects_run_id": str(first), "overpaid": []})

  async def test_says_there_is_nothing_to_pay_when_the_correction_raises_nobody_naming_the_overpaid(self, payroll: Payroll) -> None:
    original = await payroll.corrected({payroll.anna: ANNA, payroll.bertil: BERTIL})
    run = await payroll.correction({payroll.anna: {**ANNA, "net_salary": 28000}, payroll.bertil: BERTIL}, original)
    result = await payroll.prepare(run)
    assert (result.ok, result.code) == (False, "SALARY_RUN_BANK_PAYMENT_NOTHING_TO_PAY")
    assert result.details == {
      "in_payment": 0,
      "correction": {"corrects_run_id": str(original), "overpaid": [{"employee_id": str(payroll.anna), "name": "Anna Andersson", "amount": 291}]},
    }
    assert result.message_sv == "Rättelsen ger ingen skillnad att betala ut jämfört med den tidigare körningen."
    assert payroll.created == []

  async def test_refuses_rather_than_pays_the_full_net_when_the_corrected_run_cannot_be_read(self, payroll: Payroll) -> None:
    other = await make_company(payroll.session, payroll.user, active=False)
    foreign = await insert_run(payroll.session, other, payroll.user.id, period_month=10, status="corrected")
    run = await payroll.correction({payroll.anna: ANNA}, foreign)
    with pytest.raises(CorrectionChainError, match=f"corrected run {foreign} not found"):
      await payroll.prepare(run, dry_run=True)
    assert payroll.created == []
