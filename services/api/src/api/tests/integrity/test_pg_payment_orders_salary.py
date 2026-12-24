"""Port of tests/pg/payment-orders-salary.pg.test.ts (20261027100000_payment_orders_salary.sql): paying a salary run
through the bank.

create_salary_payment_orders is api.salary.payment.salary_payment_orders (amounts and accounts read from the run, the
'created' events, the replaced drafts, the replay and its mismatch, every refusal). The kept SQL pinned here is the
salary order CHECK, the composite foreign keys, one live order per employee and run, the freeze of what a salary order
pays, the run moving to paid when every payout is executed, the guard on taking a run back, and the refusal of a payment
file beside live bank payments.

The claim and the release of a signing are banking's (stubs until their chunk), so the two signing cases are needs_stub.

Dropped under PLAN 4.1 step 4 (no client database roles): the second half of 'refuses a viewer, a non-member and any
browser session', the EXECUTE grants of the function."""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.common.db_error import DatabaseError
from api.salary.payment.salary_payment_orders import create_salary_payment_orders
from api.tests.fixtures.payment_orders import DEBTOR_IBAN
from api.tests.fixtures.payroll import insert_employee, insert_row, insert_run_employee, insert_salary_run
from api.tests.fixtures.pg import insert_cash_account, insert_company_member, insert_user, refused, scalar, seed_company
from api.transactions.payments.order_release import release_payment_order
from api.transactions.payments.order_signing import claim_payment_orders_for_signing
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CLAIM = "api.transactions.payments.order_signing.claim_payment_orders_for_signing"
RELEASE = "api.transactions.payments.order_release.release_payment_order"
DEBTOR = {"iban": DEBTOR_IBAN, "bic": "ESSESESS", "name": "Företagskonto", "currency": "SEK", "bank_name": "SEB"}
INSTRUCTION = "payment_orders_salary_instruction"
LIVE_PER_EMPLOYEE = "uq_payment_orders_live_salary_per_employee"


@dataclass(frozen=True, slots=True)
class Payroll:
  company_id: UUID
  user_id: UUID
  cash_account_id: UUID
  run_id: UUID
  # Net 28 291, no override: pays 28 291.
  anna: UUID
  # Net 27 866 computed with 7 134 tax, overridden to 7 000: pays 28 000.
  bertil: UUID


async def run(session: AsyncSession, sql: str, **params: Any) -> None:
  await session.execute(text(sql), params)


async def rows(session: AsyncSession, sql: str, **params: Any) -> list[dict[str, Any]]:
  return [dict(row) for row in (await session.execute(text(sql), params)).mappings()]


async def seed_payroll(session: AsyncSession, status: str = "approved") -> Payroll:
  s = await seed_company(session)
  cash_account_id = await insert_cash_account(session, s.company_id, "1930", source="enable_banking")
  await run(session, "UPDATE cash_accounts SET iban = :iban WHERE id = :id", iban=DEBTOR_IBAN, id=cash_account_id)

  async def employee(first: str, last: str, clearing: str | None, account: str | None) -> UUID:
    return await insert_employee(session, s.company_id, s.user_id, first_name=first, last_name=last, clearing_number=clearing, bank_account_number=account)

  anna = await employee("Anna", "Andersson", "8327-9", "123 456 789-0")
  bertil = await employee("Bertil", "Berg", "6000", "123456789")
  # A nettolöneavdrag ate Cecilia's pay: she is not paid and needs no account.
  cecilia = await employee("Cecilia", "Ceder", None, None)
  run_id = await insert_salary_run(session, s.company_id, s.user_id, status=status)
  figures: tuple[tuple[UUID, int, int, dict[str, Any]], ...] = (
    (anna, 28291, 6709, {}),
    (bertil, 27866, 7134, {"tax_withheld_override": 7000, "override_reason": "Jämkning"}),
    (cecilia, 0, 0, {}),
  )
  for employee_id, net, tax, override in figures:
    await insert_run_employee(session, s.company_id, run_id, employee_id, gross_salary=35000, net_salary=net, tax_withheld=tax, **override)
  return Payroll(s.company_id, s.user_id, cash_account_id, run_id, anna, bertil)


async def create(session: AsyncSession, p: Payroll, **overrides: Any) -> dict[str, Any]:
  """One call in a subtransaction of its own, so the events of two calls read in order (see api.tests.fixtures.pg.step)."""
  arguments = {
    "company_id": p.company_id,
    "salary_run_id": str(p.run_id),
    "cash_account_id": str(p.cash_account_id),
    "debtor_snapshot": DEBTOR,
    "requested_execution_date": "2026-10-27",
    "reference": "Lön 2026-10",
    "idempotency_key": str(uuid4()),
    "confirmed_unpaid": False,
    "user_id": p.user_id,
  }
  async with session.begin_nested():
    return await create_salary_payment_orders(session, **{**arguments, **overrides})


async def created(session: AsyncSession, p: Payroll) -> dict[str, str]:
  """The orders one call made: the order id by employee id."""
  result = await create(session, p)
  assert result["ok"] is True, result
  return {order["employee_id"]: order["id"] for order in result["orders"]}


def employees_of(result: dict[str, Any]) -> list[str]:
  assert result["ok"] is True, result
  return [order["employee_id"] for order in result["orders"]]


async def set_status(session: AsyncSession, order_id: str, status: str, extra: str = "") -> None:
  await run(session, f"UPDATE payment_orders SET status = :s {extra} WHERE id = :id", s=status, id=order_id)


async def submit(session: AsyncSession, order_id: str) -> None:
  await set_status(session, order_id, "approved")
  await set_status(session, order_id, "submitted", ", provider = 'open_payments', provider_payment_id = 'pay-' || id::text")


async def execute(session: AsyncSession, order_id: str) -> None:
  """draft, approved, submitted, executed: the way the lifecycle trigger allows."""
  await submit(session, order_id)
  await set_status(session, order_id, "executed", ", executed_at = now()")


async def run_row(session: AsyncSession, run_id: UUID) -> tuple[str, datetime | None]:
  [row] = await rows(session, "SELECT status, paid_at FROM salary_runs WHERE id = :id", id=run_id)
  return row["status"], row["paid_at"]


async def count_orders(session: AsyncSession, company_id: UUID, status: str | None = None) -> int:
  sql = "SELECT count(*)::int FROM payment_orders WHERE company_id = :c AND (CAST(:s AS text) IS NULL OR status = :s)"
  return await scalar(session, sql, c=company_id, s=status)


class TestCreateSalaryPaymentOrders:
  async def test_makes_one_draft_per_employee_with_a_payout_paying_what_the_run_computed_to_the_account_on_the_card(self, session: AsyncSession) -> None:
    p = await seed_payroll(session)
    orders = await created(session, p)
    assert len(orders) == 2
    common = {
      "purpose": "salary",
      "supplier_invoice_id": None,
      "salary_run_id": p.run_id,
      "status": "draft",
      "currency": "SEK",
      "requested_execution_date": date(2026, 10, 27),
      "payee_type": "bank_account",
      "payee_source": "employee",
      "payee_check": "unchecked",
      "reference_type": "message",
      "reference": "Lön 2026-10",
      "user_id": p.user_id,
    }
    anna = {"employee_id": p.anna, "amount": Decimal("28291.00"), "payee_clearing": "83279", "payee_account": "1234567890", "payee_name": "Anna Andersson"}
    # The override moved 134 kr of tax back to the employee.
    bertil = {"employee_id": p.bertil, "amount": Decimal("28000.00"), "payee_clearing": "6000", "payee_account": "123456789", "payee_name": "Bertil Berg"}
    columns = ", ".join({**common, **anna})
    stored = await rows(session, f"SELECT {columns} FROM payment_orders WHERE salary_run_id = :r ORDER BY payee_name", r=p.run_id)
    assert stored == [{**common, **anna}, {**common, **bertil}]

    events = await rows(
      session,
      "SELECT event_type, to_status, actor_user_id FROM payment_order_events WHERE payment_order_id = ANY(:ids)",
      ids=[UUID(order_id) for order_id in orders.values()],
    )
    assert events == [{"event_type": "created", "to_status": "draft", "actor_user_id": p.user_id}] * 2

  async def test_marks_an_account_the_bank_already_paid_salary_to_as_known(self, session: AsyncSession) -> None:
    p = await seed_payroll(session)
    first = await created(session, p)
    await execute(session, first[str(p.anna)])
    # Bertil's draft is replaced; Anna is paid and stays out.
    assert list(await created(session, p)) == [str(p.bertil)]

    # Same company, a later run: Anna's account is known, Bertil's is not.
    later_run = await insert_salary_run(session, p.company_id, p.user_id, period_month=11, payment_date=date(2026, 11, 25), status="approved")
    for employee_id in (p.anna, p.bertil):
      await insert_run_employee(session, p.company_id, later_run, employee_id, gross_salary=35000, net_salary=100, tax_withheld=0)
    later = await create(session, p, salary_run_id=str(later_run))
    assert later["ok"] is True
    assert {order["employee_id"]: order["payee_check"] for order in later["orders"]} == {str(p.anna): "known", str(p.bertil): "unchecked"}

    # Another company never counts.
    elsewhere = await create(session, await seed_payroll(session))
    assert [order["payee_check"] for order in elsewhere["orders"]] == ["unchecked", "unchecked"]

  async def test_replaces_the_runs_drafts_and_leaves_an_employee_in_payment_out(self, session: AsyncSession) -> None:
    p = await seed_payroll(session)
    first = await created(session, p)
    bertil = first[str(p.bertil)]
    await set_status(session, first[str(p.anna)], "approved")

    second = await create(session, p)
    assert employees_of(second) == [str(p.bertil)]
    assert second["replaced_draft_ids"] == [bertil]

    assert await rows(session, "SELECT status, cancelled_by FROM payment_orders WHERE id = :id", id=bertil) == [
      {"status": "cancelled", "cancelled_by": p.user_id}
    ]
    events = await rows(
      session,
      "SELECT event_type, detail FROM payment_order_events WHERE payment_order_id = :id ORDER BY occurred_at, xmin::text::bigint",
      id=bertil,
    )
    assert [event["event_type"] for event in events] == ["created", "cancelled"]
    assert events[1]["detail"] == {"replaced_by_new_draft": True}

    # Everyone approved: nothing left to prepare.
    await set_status(session, second["orders"][0]["id"], "approved")
    assert await create(session, p) == {"ok": False, "code": "nothing_to_pay", "details": {"in_payment": 2}}

  async def test_pays_an_employee_again_once_the_bank_rejected_or_failed_the_payment(self, session: AsyncSession) -> None:
    p = await seed_payroll(session)
    first = await created(session, p)
    await submit(session, first[str(p.anna)])
    await set_status(session, first[str(p.anna)], "rejected")
    await set_status(session, first[str(p.bertil)], "approved")
    assert list(await created(session, p)) == [str(p.anna)]

  async def test_returns_the_same_orders_when_the_key_is_replayed_and_refuses_a_key_another_payment_used(self, session: AsyncSession) -> None:
    p = await seed_payroll(session)
    first = await create(session, p, idempotency_key="salary-replay-1")
    again = await create(session, p, idempotency_key="salary-replay-1")
    assert (first["ok"], again["ok"]) == (True, True)
    assert sorted(o["id"] for o in again["orders"]) == sorted(o["id"] for o in first["orders"])
    assert await count_orders(session, p.company_id) == 2

    keys = await rows(session, "SELECT idempotency_key FROM payment_orders WHERE salary_run_id = :r", r=p.run_id)
    assert {row["idempotency_key"] for row in keys} == {f"salary-replay-1:{p.anna}", f"salary-replay-1:{p.bertil}"}

    # A key whose orders pay another run is a caller bug.
    other_run = await insert_salary_run(session, p.company_id, p.user_id, period_month=11, payment_date=date(2026, 11, 25), status="approved")
    mismatch = await create(session, p, idempotency_key="salary-replay-1", salary_run_id=str(other_run))
    assert (mismatch["ok"], mismatch["code"]) == (False, "idempotency_mismatch")

  async def test_refuses_a_run_that_is_not_approved_paid_or_booked_and_one_not_in_the_company(self, session: AsyncSession) -> None:
    for status in ("draft", "review"):
      p = await seed_payroll(session, status)
      assert await create(session, p) == {"ok": False, "code": "run_not_payable", "details": {"status": status}}
      assert await count_orders(session, p.company_id) == 0
    p = await seed_payroll(session)
    assert await create(session, p, salary_run_id=str(uuid4())) == {"ok": False, "code": "run_not_found"}

  async def test_asks_the_person_to_confirm_nothing_was_paid_for_a_paid_or_booked_run_or_once_a_payment_file_was_made(self, session: AsyncSession) -> None:
    for status in ("paid", "booked"):
      p = await seed_payroll(session, status)
      asked = await create(session, p)
      assert (asked["ok"], asked["code"], asked["details"]["status"]) == (False, "confirmation_required", status)
      assert await count_orders(session, p.company_id) == 0
      assert (await create(session, p, confirmed_unpaid=True))["ok"] is True

    p = await seed_payroll(session)
    await run(session, "UPDATE salary_runs SET payment_file_generated_at = now(), payment_file_format = 'pain001' WHERE id = :id", id=p.run_id)
    asked = await create(session, p)
    assert (asked["ok"], asked["code"], asked["details"]["status"]) == (False, "confirmation_required", "approved")
    assert (await create(session, p, confirmed_unpaid=True))["ok"] is True

  async def test_names_every_employee_without_a_usable_account_and_writes_nothing_drafts_included(self, session: AsyncSession) -> None:
    p = await seed_payroll(session)
    first = await created(session, p)
    await run(session, "UPDATE employees SET bank_account_number = NULL WHERE id = :id", id=p.anna)
    await run(session, "UPDATE employees SET clearing_number = '12' WHERE id = :id", id=p.bertil)
    assert await create(session, p) == {
      "ok": False,
      "code": "employee_bank_missing",
      "details": {"employees": [{"employee_id": str(p.anna), "name": "Anna Andersson"}, {"employee_id": str(p.bertil), "name": "Bertil Berg"}]},
    }
    # The earlier drafts are still there: a refusal changes nothing.
    assert await count_orders(session, p.company_id, "draft") == len(first)

  async def test_refuses_an_empty_message_and_a_missing_key(self, session: AsyncSession) -> None:
    p = await seed_payroll(session)
    for overrides in ({"reference": "  "}, {"reference": None}, {"idempotency_key": None}, {"idempotency_key": "k" * 161}):
      result = await create(session, p, **overrides)
      assert (result["ok"], result["code"]) == (False, "invalid_payload")
    assert await count_orders(session, p.company_id) == 0

  async def test_refuses_a_sandbox_company_even_when_called_directly(self, session: AsyncSession) -> None:
    p = await seed_payroll(session)
    await run(
      session,
      """
        INSERT INTO company_settings (user_id, company_id, is_sandbox) VALUES (:u, :c, true)
        ON CONFLICT (company_id) DO UPDATE SET is_sandbox = true
      """,
      u=p.user_id,
      c=p.company_id,
    )
    result = await create(session, p)
    assert (result["ok"], result["code"]) == (False, "sandbox")
    assert await count_orders(session, p.company_id) == 0

  async def test_refuses_a_viewer_and_a_non_member(self, session: AsyncSession) -> None:
    p = await seed_payroll(session)
    viewer = await insert_user(session)
    await insert_company_member(session, p.company_id, viewer, "viewer")
    for caller in (viewer, await insert_user(session)):
      with pytest.raises(DatabaseError, match="no write role"):
        await create(session, p, user_id=caller)
    assert await count_orders(session, p.company_id) == 0


async def insert_order(session: AsyncSession, p: Payroll, **overrides: Any) -> None:
  row = {
    "company_id": p.company_id,
    "user_id": p.user_id,
    "purpose": "salary",
    "salary_run_id": p.run_id,
    "employee_id": p.anna,
    "amount": 10,
    "requested_execution_date": date(2026, 10, 27),
    "cash_account_id": p.cash_account_id,
    "debtor_snapshot": f'{{"iban": "{DEBTOR_IBAN}", "bic": "ESSESESS", "currency": "SEK"}}',
    "payee_type": "bank_account",
    "payee_clearing": "83279",
    "payee_account": "1234567890",
    "payee_name": "Anna Andersson",
    "payee_source": "employee",
    "reference_type": "message",
    "reference": "Lön 2026-10",
    "idempotency_key": str(uuid4()),
    **overrides,
  }
  await insert_row(session, "payment_orders", row)


class TestWhatASalaryOrderIs:
  async def test_pins_a_salary_order_to_a_run_an_employee_a_domestic_account_of_digits_the_employee_as_source_and_sek(self, session: AsyncSession) -> None:
    p = await seed_payroll(session)
    wrong: tuple[dict[str, Any], ...] = (
      {"salary_run_id": None},
      {"employee_id": None},
      {"payee_type": "bankgiro", "payee_bankgiro": "50501055", "payee_clearing": None, "payee_account": None},
      {"payee_clearing": "83A7"},
      {"payee_account": "1234-567"},
      {"payee_source": "supplier"},
      {"reference_type": "ocr", "reference": "1234"},
      {"currency": "EUR"},
    )
    for overrides in wrong:
      async with refused(session, INSTRUCTION):
        await insert_order(session, p, **overrides)
    await insert_order(session, p)

  async def test_never_gives_another_purpose_a_run_an_employee_or_the_employee_as_payee_source(self, session: AsyncSession) -> None:
    p = await seed_payroll(session)
    skattekonto = {
      "purpose": "skattekonto",
      "payee_type": "bankgiro",
      "payee_bankgiro": "50501055",
      "payee_clearing": None,
      "payee_account": None,
      "payee_name": "Skatteverket",
      "payee_source": "skatteverket",
      "reference_type": "ocr",
      "reference": "1655446688087",
    }
    for overrides in ({"employee_id": None}, {"salary_run_id": None}):
      async with refused(session, INSTRUCTION):
        await insert_order(session, p, **{**skattekonto, **overrides})
    alone = {**skattekonto, "salary_run_id": None, "employee_id": None}
    async with refused(session, r"payment_orders_(salary|skattekonto)_instruction"):
      await insert_order(session, p, **{**alone, "payee_source": "employee"})
    await insert_order(session, p, **alone)

  async def test_refuses_a_run_or_an_employee_of_another_company(self, session: AsyncSession) -> None:
    p = await seed_payroll(session)
    other = await seed_payroll(session)
    async with refused(session, "fk_payment_orders_salary_run"):
      await insert_order(session, p, salary_run_id=other.run_id)
    async with refused(session, "fk_payment_orders_employee"):
      await insert_order(session, p, employee_id=other.anna)

  async def test_holds_one_live_order_per_employee_and_run_executed_included(self, session: AsyncSession) -> None:
    p = await seed_payroll(session)
    orders = await created(session, p)
    async with refused(session, LIVE_PER_EMPLOYEE):
      await insert_order(session, p)

    await execute(session, orders[str(p.anna)])
    async with refused(session, LIVE_PER_EMPLOYEE):
      await insert_order(session, p)

    # A rejected one frees Bertil.
    await submit(session, orders[str(p.bertil)])
    await set_status(session, orders[str(p.bertil)], "rejected")
    await insert_order(session, p, employee_id=p.bertil, payee_clearing="6000", payee_account="123456789", payee_name="Bertil Berg")

  async def test_never_changes_what_a_salary_order_pays_a_draft_included_the_day_may_still_move(self, session: AsyncSession) -> None:
    p = await seed_payroll(session)
    order_id = (await created(session, p))[str(p.anna)]
    other = await seed_payroll(session)
    computed = r"pays what the run computed"
    refusals = (
      ("amount = 1", computed),
      ("payee_account = '9999999999'", computed),
      ("payee_name = 'Någon Annan'", computed),
      ("reference = 'Bonus'", computed),
      (f"employee_id = '{p.bertil}'", "never change"),
      (f"salary_run_id = '{other.run_id}'", "never change|fk_payment_orders_salary_run"),
    )
    for assignment, message in refusals:
      async with refused(session, message):
        await run(session, f"UPDATE payment_orders SET {assignment} WHERE id = :id", id=order_id)
    await run(session, "UPDATE payment_orders SET requested_execution_date = '2026-10-28' WHERE id = :id", id=order_id)


class TestTheRunFollowsItsBankPayments:
  async def test_moves_an_approved_run_to_paid_once_every_employee_with_a_payout_has_an_executed_payment(self, session: AsyncSession) -> None:
    p = await seed_payroll(session)
    orders = await created(session, p)
    await execute(session, orders[str(p.anna)])
    assert await run_row(session, p.run_id) == ("approved", None)

    await execute(session, orders[str(p.bertil)])
    status, paid_at = await run_row(session, p.run_id)
    assert status == "paid"
    assert paid_at is not None

  async def test_leaves_a_run_that_is_paid_or_booked_already_as_it_is(self, session: AsyncSession) -> None:
    p = await seed_payroll(session, "booked")
    result = await create(session, p, confirmed_unpaid=True)
    assert len(result["orders"]) == 2
    for order in result["orders"]:
      await execute(session, order["id"])
    assert await run_row(session, p.run_id) == ("booked", None)

  async def test_refuses_to_take_a_run_back_while_a_payment_is_approved_at_the_bank_or_executed(self, session: AsyncSession) -> None:
    p = await seed_payroll(session)
    await set_status(session, (await created(session, p))[str(p.anna)], "approved")
    async with refused(session, r"bank payment\(s\) approved, at the bank or executed"):
      await run(session, "UPDATE salary_runs SET status = 'review' WHERE id = :id", id=p.run_id)
    assert (await run_row(session, p.run_id))[0] == "approved"
    # Nothing was cancelled by the refused recall.
    assert await count_orders(session, p.company_id, "draft") == 1

  async def test_cancels_the_runs_drafts_when_it_is_taken_back(self, session: AsyncSession) -> None:
    p = await seed_payroll(session)
    orders = await created(session, p)
    await run(session, "UPDATE salary_runs SET status = 'review' WHERE id = :id", id=p.run_id)
    assert await count_orders(session, p.company_id, "cancelled") == 2
    events = await rows(
      session,
      "SELECT detail FROM payment_order_events WHERE payment_order_id = ANY(:ids) AND event_type = 'cancelled'",
      ids=[UUID(order_id) for order_id in orders.values()],
    )
    assert events == [{"detail": {"reason": "salary_run_recalled"}}] * 2

  async def test_refuses_a_payment_file_while_a_bank_payment_of_the_run_is_live_and_allows_one_once_they_are_cancelled(self, session: AsyncSession) -> None:
    p = await seed_payroll(session)
    orders = await created(session, p)

    async def archive() -> None:
      await insert_row(
        session,
        "salary_payment_files",
        {
          "company_id": p.company_id,
          "salary_run_id": p.run_id,
          "user_id": p.user_id,
          "format": "pain001",
          "filename": "lon_2026-10.xml",
          "content_type": "application/xml",
          "charset": "utf-8",
          "content": "<x/>",
          "sha256": "a" * 64,
          "byte_size": 4,
          "payment_date": date(2026, 10, 25),
          "employee_count": 2,
          "total_amount": 56291,
        },
      )

    async with refused(session, "paid through the bank"):
      await archive()
    for order_id in orders.values():
      await set_status(session, order_id, "cancelled", ", cancelled_at = now()")
    await archive()


class TestSigningASalaryOrder:
  @pytest.mark.needs_stub(CLAIM)
  async def test_claims_the_runs_payments_as_one_basket_signing(self, session: AsyncSession) -> None:
    p = await seed_payroll(session)
    order_ids = [UUID(order_id) for order_id in (await created(session, p)).values()]
    for order_id in order_ids:
      await set_status(session, str(order_id), "approved")
    result = await claim_payment_orders_for_signing(session, p.company_id, order_ids, "open_payments", p.user_id)
    assert result["ok"] is True
    batch = result["batch"]
    assert (batch["signing_target"], batch["order_count"], batch["status"]) == ("basket", 2, "created")
    assert Decimal(str(batch["total_amount"])) == 56291

  @pytest.mark.needs_stub(f"{CLAIM}/{RELEASE}")
  async def test_goes_back_to_approved_when_the_bank_confirmed_the_cancel_of_its_payment(self, session: AsyncSession) -> None:
    p = await seed_payroll(session)
    order_id = (await created(session, p))[str(p.anna)]
    await set_status(session, order_id, "approved")
    claimed = await claim_payment_orders_for_signing(session, p.company_id, [UUID(order_id)], "open_payments", p.user_id)
    await run(session, "UPDATE payment_orders SET provider_payment_id = 'sal-pay-1', status = 'awaiting_signature' WHERE id = :id", id=order_id)
    released = await release_payment_order(
      session, p.company_id, UUID(order_id), UUID(str(claimed["batch"]["id"])), "sal-pay-1", "CANC", "SIGNING_STOPPED", None, p.user_id
    )
    assert released == {"ok": True, "status": "approved"}
