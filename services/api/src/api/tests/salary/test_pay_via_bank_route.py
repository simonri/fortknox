"""Port of src/app/api/salary/runs/[id]/payment/pay-via-bank/__tests__/route.test.ts (7 cases), whose service was mocked.
TestPreparesThePayments runs the service and the port of create_salary_payment_orders on real rows (the service's own
suite, lib/salary/payment/__tests__/pay-via-bank.test.ts, comes with salary.api.13)."""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.common.db_error import DatabaseError
from api.models.user import User
from api.salary.payment import pay_via_bank
from api.salary.payment.salary_payment_orders import create_salary_payment_orders
from api.tests.salary.conftest import anonymous, as_viewer, count, insert_cash_account, insert_employee, insert_row, insert_run, insert_run_employee
from api.tests.tenancy.conftest import make_company
from api.transactions.payments import payments_door
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

RUN, ACCOUNT = str(uuid4()), str(uuid4())


def url(run_id: Any = RUN) -> str:
  return f"/salary/runs/{run_id}/payment/pay-via-bank"


@pytest.fixture
def prepare(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
  state: dict[str, Any] = {"calls": [], "result": None}

  async def fake(ctx: Any, **kwargs: Any) -> Any:
    state["calls"].append({"company_id": ctx.company_id, "user_id": ctx.user_id, **kwargs})
    return state["result"]

  monkeypatch.setattr(pay_via_bank, "prepare_salary_bank_payment", fake)
  return state


class TestRoute:
  async def test_answers_401_without_a_session(self, app: FastAPI, prepare: dict[str, Any]) -> None:
    assert (await anonymous(app, "POST", url(), json={"cash_account_id": ACCOUNT})).status_code == 401
    assert prepare["calls"] == []

  async def test_answers_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, prepare: dict[str, Any]) -> None:
    await as_viewer(session, company, user)
    assert (await client.post(url(), json={"cash_account_id": ACCOUNT})).status_code == 403
    assert prepare["calls"] == []

  @pytest.mark.parametrize(
    "body",
    [
      {},
      {"cash_account_id": "acct-1"},
      {"cash_account_id": ACCOUNT, "execution_date": "27/10/2026"},
      {"cash_account_id": ACCOUNT, "execution_date": "2026-02-30"},
      {"cash_account_id": ACCOUNT, "confirmed_unpaid": "yes"},
    ],
  )
  async def test_answers_400_for_a_missing_account_a_date_that_is_no_date_and_a_confirmation_that_is_no_boolean(
    self, client: httpx.AsyncClient, company: UUID, prepare: dict[str, Any], body: dict[str, Any]
  ) -> None:
    assert (await client.post(url(), json=body)).status_code == 400
    assert prepare["calls"] == []

  async def test_creates_the_drafts_and_answers_201_with_them(self, client: httpx.AsyncClient, company: UUID, user: User, prepare: dict[str, Any]) -> None:
    data = {"orders": [{"id": "order-1", "purpose": "salary"}], "replaced_draft_ids": [], "warnings": [], "total": 28291}
    prepare["result"] = OperationOutcome(ok=True, data=data)
    response = await client.post(url(), json={"cash_account_id": ACCOUNT, "execution_date": "2026-10-27", "confirmed_unpaid": True})
    assert (response.status_code, response.json()["data"]) == (201, data)
    [call] = prepare["calls"]
    assert len(call.pop("today")) == 10
    assert call == {
      "company_id": company,
      "user_id": user.id,
      "salary_run_id": RUN,
      "cash_account_id": ACCOUNT,
      "execution_date": "2026-10-27",
      "confirmed_unpaid": True,
      "dry_run": False,
    }

  async def test_answers_the_preview_of_a_dry_run_with_200_the_day_left_to_the_service(
    self, client: httpx.AsyncClient, company: UUID, prepare: dict[str, Any]
  ) -> None:
    prepare["result"] = OperationOutcome(ok=True, dry_run=True, preview={"total": 56291})
    response = await client.post(url(), json={"cash_account_id": ACCOUNT, "dry_run": True})
    assert (response.status_code, response.json()["data"]) == (200, {"total": 56291})
    [call] = prepare["calls"]
    assert (call["execution_date"], call["confirmed_unpaid"], call["dry_run"]) == (None, False, True)

  async def test_answers_404_for_a_run_the_company_does_not_have(self, client: httpx.AsyncClient, company: UUID, prepare: dict[str, Any]) -> None:
    prepare["result"] = OperationOutcome(ok=False, code="SALARY_RUN_NOT_FOUND")
    response = await client.post(url(), json={"cash_account_id": ACCOUNT})
    assert (response.status_code, response.json()["error"]["code"]) == (404, "SALARY_RUN_NOT_FOUND")

  async def test_answers_a_refusal_in_swedish_with_its_code_and_details(self, client: httpx.AsyncClient, company: UUID, prepare: dict[str, Any]) -> None:
    details = {"employees": [{"employee_id": "emp-anna", "name": "Anna Andersson"}]}
    prepare["result"] = OperationOutcome(ok=False, code="SALARY_RUN_BANK_PAYMENT_EMPLOYEE_BANK_MISSING", details=details)
    response = await client.post(url(), json={"cash_account_id": ACCOUNT})
    error = response.json()["error"]
    assert (response.status_code, error["code"], error["details"]) == (422, "SALARY_RUN_BANK_PAYMENT_EMPLOYEE_BANK_MISSING", details)
    assert "saknar clearingnummer eller kontonummer" in error["message"]

  async def test_passes_the_services_own_swedish_sentence_through_for_an_account_the_bank_cannot_pay_to(
    self, client: httpx.AsyncClient, company: UUID, prepare: dict[str, Any]
  ) -> None:
    sentence = "Bertil Berg: clearingnumret ska ha fyra eller fem siffror."
    prepare["result"] = OperationOutcome(ok=False, code="SALARY_RUN_BANK_PAYMENT_EMPLOYEE_BANK_INVALID", message_sv=sentence, details={})
    response = await client.post(url(), json={"cash_account_id": ACCOUNT})
    assert (response.status_code, response.json()["error"]["message"]) == (422, sentence)


class Payroll:
  """An approved run (payday 2030-10-25, a Friday) paying Anna 28 291 and Bertil 28 000 from a connected account."""

  def __init__(self, session: AsyncSession, client: httpx.AsyncClient, company: UUID, user: User) -> None:
    self.session, self.client, self.company, self.user = session, client, company, user

  async def seed(self) -> None:
    session, company, user = self.session, self.company, self.user
    await session.execute(text("DELETE FROM cash_accounts WHERE company_id = :c"), {"c": company})
    bank = {
      "company_id": company,
      "user_id": user.id,
      "bank_name": "SEB",
      "bic": "ESSESESS",
      "status": "active",
      "provider": "enable_banking",
      "psu_type": "business",
    }
    connection = await insert_row(session, "bank_connections", bank)
    self.account = await insert_cash_account(session, company, iban="SE4550000000058398257466", bank_connection_id=connection)
    self.run = await insert_run(session, company, user.id, period_year=2030, period_month=10, status="approved")
    self.anna = await self.add("Anna", 28291, clearing_number="8327-9", bank_account_number="123 456-9")
    self.bertil = await self.add("Bertil", 27866, tax=7134, override=7000, clearing_number="6000", bank_account_number="123456789")

  async def add(self, name: str, net: float, *, tax: float = 6000, override: float | None = None, **card: Any) -> UUID:
    employee = await insert_employee(
      self.session, self.company, self.user.id, first_name=name, last_name="Test", personnummer=f"19020304{len(name):04d}", **card
    )
    figures = {"net_salary": net, "tax_withheld": tax, "tax_withheld_override": override, "override_reason": None if override is None else "Beslut"}
    await insert_run_employee(self.session, self.company, self.run, employee, **figures)
    return employee

  async def post(self, **body: Any) -> httpx.Response:
    return await self.client.post(url(self.run), json={"cash_account_id": str(self.account), **body})

  async def rows(self, sql: str) -> list[tuple[Any, ...]]:
    return [tuple(r) for r in await self.session.execute(text(sql), {"c": self.company, "r": self.run})]

  async def make_sandbox(self) -> None:
    """is_sandbox is set by the system when the company is created and never changed, so the row is made anew."""
    await self.session.execute(text("SELECT set_config('app.user_id', '', true)"))
    await self.session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": self.company})
    await self.session.execute(
      text("INSERT INTO company_settings (user_id, company_id, company_name, is_sandbox) VALUES (:u, :c, 'Demo AB', true)"),
      {"u": self.user.id, "c": self.company},
    )

  async def statuses(self) -> list[tuple[Any, ...]]:
    return await self.rows("SELECT status, count(*) FROM payment_orders WHERE salary_run_id = :r GROUP BY status ORDER BY status")


@pytest_asyncio.fixture
async def payroll(session: AsyncSession, client: httpx.AsyncClient, company: UUID, user: User) -> Payroll:
  payroll = Payroll(session, client, company, user)
  await payroll.seed()
  return payroll


class TestPreparesThePayments:
  async def test_the_preview_names_every_payment_and_writes_nothing(self, payroll: Payroll) -> None:
    response = await payroll.post(dry_run=True)
    assert response.status_code == 200, response.text
    preview = response.json()["data"]
    assert preview["payees"] == [
      {
        "employee_id": str(payroll.anna),
        "name": "Anna Test",
        "masked_account": preview["payees"][0]["masked_account"],
        "amount": 28291,
        "known_account": False,
      },
      {
        "employee_id": str(payroll.bertil),
        "name": "Bertil Test",
        "masked_account": preview["payees"][1]["masked_account"],
        "amount": 28000,
        "known_account": False,
      },
    ]
    assert "123456789" not in response.text
    # The banking day before payday, so the money is there on payday.
    assert (preview["requested_execution_date"], preview["payment_date"], preview["date_moved_from"]) == ("2030-10-24", "2030-10-25", None)
    assert (preview["total"], preview["reference"], preview["period"], preview["currency"]) == (56291, "Lön 2030-10", "2030-10", "SEK")
    assert preview["debtor"] == {"bank_name": "SEB", "bic": "ESSESESS"}
    assert [preview[k] for k in ("zero_payouts", "in_payment", "replaces_drafts", "confirmation_required", "correction", "warnings")] == [
      0,
      0,
      0,
      None,
      None,
      [],
    ]
    assert await payroll.statuses() == []

  async def test_creates_one_draft_per_employee_and_a_second_preparation_replaces_them(self, payroll: Payroll) -> None:
    response = await payroll.post()
    assert response.status_code == 201, response.text
    data = response.json()["data"]
    assert (data["total"], data["replaced_draft_ids"], data["warnings"], len(data["orders"])) == (56291, [], [], 2)
    orders = await payroll.rows(
      "SELECT employee_id, amount, payee_clearing, payee_account, payee_name, payee_source, payee_check, reference_type, reference, purpose, "
      + "requested_execution_date::text FROM payment_orders WHERE salary_run_id = :r ORDER BY payee_name"
    )
    shared = ("employee", "unchecked", "message", "Lön 2030-10", "salary", "2030-10-24")
    assert orders == [
      (payroll.anna, 28291, "83279", "1234569", "Anna Test", *shared),
      (payroll.bertil, 28000, "6000", "123456789", "Bertil Test", *shared),
    ]

    # Another day: Saturday moves to the next banking day, and it is after payday.
    again = (await payroll.post(execution_date="2030-10-26")).json()["data"]
    assert sorted(again["replaced_draft_ids"]) == sorted(order["id"] for order in data["orders"])
    assert again["warnings"] == [
      {"code": "date_moved", "from": "2030-10-26", "to": "2030-10-28"},
      {"code": "after_payday", "payday": "2030-10-25"},
    ]
    assert await payroll.statuses() == [("cancelled", 2), ("draft", 2)]
    events = await payroll.rows(
      "SELECT e.event_type, e.from_status, e.to_status, e.actor_user_id, e.detail, count(*) FROM payment_order_events e "
      + "JOIN payment_orders o ON o.id = e.payment_order_id WHERE o.salary_run_id = :r GROUP BY 1, 2, 3, 4, 5 ORDER BY 1"
    )
    assert [(e[0], e[1], e[2], e[3], e[5]) for e in events] == [
      ("cancelled", "draft", "cancelled", payroll.user.id, 2),
      ("created", None, "draft", payroll.user.id, 4),
    ]
    assert events[0][4] == {"replaced_by_new_draft": True}

  async def test_an_employee_in_payment_is_not_paid_twice(self, payroll: Payroll) -> None:
    await payroll.post()
    approve = (
      "UPDATE payment_orders SET status = 'approved', approved_at = now(), approved_by = :u WHERE salary_run_id = :r AND employee_id = :e AND status = 'draft'"
    )
    await payroll.session.execute(text(approve), {"u": payroll.user.id, "r": payroll.run, "e": payroll.anna})
    second = await payroll.post()
    assert [order["payee_name"] for order in second.json()["data"]["orders"]] == ["Bertil Test"]
    await payroll.session.execute(text(approve), {"u": payroll.user.id, "r": payroll.run, "e": payroll.bertil})
    for body in ({}, {"dry_run": True}):
      refused = await payroll.post(**body)
      assert refused.json()["error"]["code"] == "SALARY_RUN_BANK_PAYMENT_NOTHING_TO_PAY"
      assert refused.json()["error"]["details"] == {"in_payment": 2}

  async def test_a_missing_and_a_wrong_employee_account_are_named_before_anything_is_written(self, payroll: Payroll) -> None:
    cecilia = await payroll.add("Cecilia", 100)
    missing = (await payroll.post()).json()["error"]
    assert (missing["code"], missing["details"]) == (
      "SALARY_RUN_BANK_PAYMENT_EMPLOYEE_BANK_MISSING",
      {"employees": [{"employee_id": str(cecilia), "name": "Cecilia Test"}]},
    )
    await payroll.session.execute(text("UPDATE employees SET clearing_number = '12', bank_account_number = '123456789' WHERE id = :e"), {"e": cecilia})
    invalid = (await payroll.post()).json()["error"]
    assert invalid["code"] == "SALARY_RUN_BANK_PAYMENT_EMPLOYEE_BANK_INVALID"
    assert "Cecilia Test" in invalid["message"]
    assert await payroll.statuses() == []

  async def test_a_paid_run_needs_the_persons_confirmation(self, payroll: Payroll) -> None:
    await payroll.session.execute(text("UPDATE salary_runs SET status = 'paid', paid_at = now() WHERE id = :r"), {"r": payroll.run})
    refused = await payroll.post()
    assert refused.json()["error"]["code"] == "SALARY_RUN_BANK_PAYMENT_CONFIRMATION_REQUIRED"
    assert refused.json()["error"]["details"] == {"status": "paid", "payment_file_generated_at": None}
    assert (await payroll.post(dry_run=True)).json()["data"]["confirmation_required"] == {"status": "paid", "payment_file_generated_at": None}
    assert (await payroll.post(confirmed_unpaid=True)).status_code == 201

  async def test_refuses_a_draft_run_a_past_day_a_foreign_run_and_an_unknown_account(self, payroll: Payroll) -> None:
    assert (await payroll.post(execution_date="2020-01-01")).json()["error"]["details"]["reason"] == "in_the_past"
    assert (await payroll.post(cash_account_id=ACCOUNT)).json()["error"]["code"] == "PAYMENT_ORDERS_ACCOUNT_NOT_PAYABLE"
    other = await make_company(payroll.session, payroll.user, active=False)
    foreign = await insert_run(payroll.session, other, payroll.user.id, status="approved")
    assert (await payroll.client.post(url(foreign), json={"cash_account_id": str(payroll.account)})).status_code == 404
    draft = await insert_run(payroll.session, payroll.company, payroll.user.id)
    refused = await payroll.client.post(url(draft), json={"cash_account_id": str(payroll.account)})
    assert refused.json()["error"]["code"] == "SALARY_RUN_BANK_PAYMENT_NOT_READY"

  async def test_never_in_a_sandbox_company_or_without_a_provider(self, payroll: Payroll, monkeypatch: pytest.MonkeyPatch) -> None:
    async def closed(session: AsyncSession, company_id: Any) -> dict[str, Any]:
      return {"ok": False, "reason": "no_provider"}

    with monkeypatch.context() as patched:
      patched.setattr(payments_door, "open_payments_door", closed)
      assert (await payroll.post()).json()["error"]["details"] == {"reason": "no_provider"}
    await payroll.make_sandbox()
    refused = (await payroll.post()).json()["error"]
    assert (refused["code"], refused["details"]) == ("PAYMENTS_UNAVAILABLE", {"reason": "sandbox"})


class TestCreateSalaryPaymentOrders:
  """The refusals of the function's own that its service catches first."""

  async def create(self, payroll: Payroll, **overrides: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {
      "company_id": payroll.company,
      "salary_run_id": str(payroll.run),
      "cash_account_id": str(payroll.account),
      "debtor_snapshot": {"iban": "SE4550000000058398257466"},
      "requested_execution_date": "2030-10-24",
      "reference": "Lön 2030-10",
      "idempotency_key": "key-1",
      "confirmed_unpaid": False,
      "user_id": payroll.user.id,
    }
    return await create_salary_payment_orders(payroll.session, **{**arguments, **overrides})

  async def test_a_replayed_key_answers_the_same_orders_and_another_runs_key_is_a_mismatch(self, payroll: Payroll) -> None:
    first = await self.create(payroll)
    assert first["ok"]
    replay = await self.create(payroll)
    assert (replay["replaced_draft_ids"], {o["id"] for o in replay["orders"]}) == ([], {o["id"] for o in first["orders"]})
    assert await payroll.statuses() == [("draft", 2)]
    other = await insert_run(payroll.session, payroll.company, payroll.user.id, period_month=8, status="approved")
    mismatch = await self.create(payroll, salary_run_id=str(other))
    assert (mismatch["code"], mismatch["details"]["idempotency_key"]) == ("idempotency_mismatch", "key-1")

  async def test_refuses_what_its_service_refuses_first(self, payroll: Payroll) -> None:
    assert (await self.create(payroll, idempotency_key="k" * 161))["code"] == "invalid_payload"
    assert (await self.create(payroll, reference=" "))["code"] == "invalid_payload"
    assert (await self.create(payroll, salary_run_id=str(uuid4())))["code"] == "run_not_found"
    cecilia = await payroll.add("Cecilia", 100)
    missing = await self.create(payroll)
    assert (missing["code"], missing["details"]) == ("employee_bank_missing", {"employees": [{"employee_id": str(cecilia), "name": "Cecilia Test"}]})
    await payroll.make_sandbox()
    assert (await self.create(payroll))["code"] == "sandbox"
    assert await payroll.statuses() == []

  async def test_a_caller_without_a_write_role_raises(self, payroll: Payroll) -> None:
    await as_viewer(payroll.session, payroll.company, payroll.user)
    with pytest.raises(DatabaseError, match="no write role"):
      await self.create(payroll)
    assert await count(payroll.session, "SELECT count(*) FROM payment_orders WHERE company_id = :c", c=payroll.company) == 0
