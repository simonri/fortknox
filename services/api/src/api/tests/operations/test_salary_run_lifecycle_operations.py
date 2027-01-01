"""The salary run lifecycle operations run their services (src/lib/operations/salary-run-lifecycle.ts). Accounted tests them through the v1
routes, whose test file (lifecycle-operations.test.ts) comes with those routes (public_api.api.08); what each operation says of itself and
accepts is pinned to Accounted in tests/parity/agent/test_parity_agent_api09_part3.py."""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.mailer.service import SendEmailResult
from api.models.user import User
from api.operations.salary_run_lifecycle import (
  SALARY_RUN_LIFECYCLE_OPERATIONS,
  SALARY_RUNS_ATTACH_EXPENSE_CLAIMS,
  SALARY_RUNS_REVERT,
  SALARY_RUNS_SEND_PAYSLIPS,
  SALARY_RUNS_UNAPPROVE,
)
from api.operations.types import Operation
from api.salary.payslips import send_digital_mailbox
from api.tests.banking.conftest import replica
from api.tests.operations.door import Door
from api.tests.salary.conftest import company as company
from api.tests.salary.conftest import count, insert_employee, insert_run, insert_run_employee, row, skip_writes
from api.tests.salary.conftest import emitted as emitted
from api.tests.salary.test_expense_claim_lines import _claim as insert_claim
from api.tests.salary.test_run_payslips_send_route import World, approved_run, deliveries, employee_on, two_on
from api.tests.salary.test_run_payslips_send_route import world as world
from api.tests.salary.test_run_recall_routes import agi
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture
def door(session: AsyncSession, company: UUID, user: User) -> Door:
  return Door(session, company, user.id)


def _run(run_id: UUID) -> dict[str, Any]:
  return {"salary_run_id": str(run_id)}


@pytest.mark.parametrize("operation", SALARY_RUN_LIFECYCLE_OPERATIONS, ids=lambda operation: operation.id)
async def test_another_companys_run_is_not_found(operation: Operation, door: Door, user: User, world: World) -> None:
  other = await make_company(door.session, user, active=False)
  body = _run(await insert_run(door.session, other, user.id))
  if operation is SALARY_RUNS_ATTACH_EXPENSE_CLAIMS:
    body["employee_id"] = str(uuid4())
  for dry_run in (True, False):
    assert (await door.call(operation, body, dry_run=dry_run)).code == "SALARY_RUN_NOT_FOUND"


class TestSendPayslips:
  async def test_a_dry_run_names_who_gets_a_link_and_sends_nothing(self, door: Door, user: User, world: World) -> None:
    run_id = await approved_run(door.session, user, door.company_id)
    anna = await employee_on(door.session, user, door.company_id, run_id, "anna@example.test")
    bo = await insert_employee(door.session, door.company_id, user.id, personnummer="199001011002", first_name="Björn", last_name="Berg", email=None)
    await insert_run_employee(door.session, door.company_id, run_id, bo)

    outcome = await door.call(SALARY_RUNS_SEND_PAYSLIPS, _run(run_id), dry_run=True)

    assert (outcome.ok, outcome.dry_run, outcome.data) == (True, True, None)
    assert (outcome.preview["would_email"], outcome.preview["employees_missing_email"]) == (1, ["Björn Berg"])
    assert outcome.preview["recipients"] == [
      {"employee_id": str(anna), "employee_name": "Anna A", "has_email": True},
      {"employee_id": str(bo), "employee_name": "Björn Berg", "has_email": False},
    ]
    # Never the addresses, never a personnummer.
    assert not any(secret in str(outcome.preview) for secret in ("anna@example.test", "personnummer"))
    assert (world.email.calls, await deliveries(door.session, run_id)) == ([], [])
    assert await count(door.session, "SELECT count(*) FROM salary_payslip_links WHERE salary_run_id = :r", r=run_id) == 0

  async def test_emails_the_named_employees_and_reports_each_delivery(self, door: Door, user: User, world: World) -> None:
    run_id = await approved_run(door.session, user, door.company_id)
    anna, bo = await two_on(door.session, user, door.company_id, run_id)

    data = (await door.call(SALARY_RUNS_SEND_PAYSLIPS, {**_run(run_id), "employee_ids": [str(bo)]})).data
    assert data == {
      **_run(run_id),
      "sent": 1,
      "skipped": 0,
      "failed": 0,
      "total": 1,
      "deliveries": [{"employee_id": str(bo), "employee_name": "Bo B", "status": "sent", "channel": "email", "error": None}],
    }
    assert [mail.to for mail in world.email.calls] == ["bo@example.test"]
    assert [(log["employee_id"], log["user_id"]) for log in await deliveries(door.session, run_id)] == [(bo, user.id)]

    world.email.result = SendEmailResult(success=False, error="rate limited")
    failed = (await door.call(SALARY_RUNS_SEND_PAYSLIPS, {**_run(run_id), "employee_ids": [str(anna)]})).data
    assert (failed["sent"], failed["failed"], failed["deliveries"][0]["status"], failed["deliveries"][0]["error"]) == (0, 1, "failed", "rate limited")

  async def test_asks_for_the_mailbox_channel_and_passes_its_refusal_on_whole(
    self, door: Door, user: User, world: World, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    run_id = await approved_run(door.session, user, door.company_id)
    await two_on(door.session, user, door.company_id, run_id)
    asked: list[Any] = []

    async def not_active(_session: Any, company_id: Any, provider: str) -> dict[str, Any]:
      asked.append((company_id, provider))
      return {"code": "DIGITAL_MAILBOX_SENDING_NOT_ACTIVE", "details": {"state": "off"}, "messageSv": "sv", "messageEn": "en", "remediation": {"action": "x"}}

    monkeypatch.setattr(send_digital_mailbox, "payslip_mailbox_block", not_active)
    outcome = await door.call(SALARY_RUNS_SEND_PAYSLIPS, {**_run(run_id), "channel": "kivra"})
    assert asked == [(door.company_id, "kivra")]
    assert (outcome.ok, outcome.code, outcome.details) == (False, "DIGITAL_MAILBOX_SENDING_NOT_ACTIVE", {"channel": "kivra", "state": "off"})
    assert (outcome.message_sv, outcome.message_en, outcome.remediation) == ("sv", "en", {"action": "x"})
    assert world.email.calls == []

  async def test_refuses_a_run_not_approved_a_stranger_a_missing_capability_and_the_sandbox(self, door: Door, user: User, world: World) -> None:
    review = await approved_run(door.session, user, door.company_id, status="review")
    refused = await door.call(SALARY_RUNS_SEND_PAYSLIPS, _run(review))
    assert (refused.code, refused.details) == ("SALARY_PAYSLIPS_SEND_INVALID_STATUS", {"current_status": "review"})

    await door.session.execute(text("UPDATE salary_runs SET status = 'approved' WHERE id = :r"), {"r": review})
    assert (await door.call(SALARY_RUNS_SEND_PAYSLIPS, _run(review))).code == "SALARY_PAYSLIPS_NO_EMPLOYEES"
    await employee_on(door.session, user, door.company_id, review, "anna@example.test")
    stranger = str(uuid4())
    refused = await door.call(SALARY_RUNS_SEND_PAYSLIPS, {**_run(review), "employee_ids": [stranger]})
    assert (refused.code, refused.details) == ("SALARY_PAYSLIPS_EMPLOYEE_NOT_ON_RUN", {"employee_ids": [stranger]})

    world.capability["email_send"] = False
    refused = await door.call(SALARY_RUNS_SEND_PAYSLIPS, _run(review))
    assert (refused.code, refused.details) == ("SALARY_PAYSLIPS_SEND_CAPABILITY_BLOCKED", {"capability": "email_send"})
    assert refused.message_sv
    async with replica(door.session):
      await door.session.execute(text("UPDATE company_settings SET is_sandbox = true WHERE company_id = :c"), {"c": door.company_id})
    assert (await door.call(SALARY_RUNS_SEND_PAYSLIPS, _run(review))).code == "SALARY_PAYSLIPS_SEND_SANDBOX"
    assert world.email.calls == []


class TestRevert:
  async def test_sends_a_run_in_review_back_to_draft(self, door: Door, user: User) -> None:
    run_id = await insert_run(door.session, door.company_id, user.id, status="review")
    assert (await door.call(SALARY_RUNS_REVERT, _run(run_id), dry_run=True)).preview["would_change_status_to"] == "draft"
    assert (await row(door.session, "salary_runs", run_id))["status"] == "review"
    assert (await door.call(SALARY_RUNS_REVERT, _run(run_id))).data == {**_run(run_id), "status": "draft"}
    assert (await row(door.session, "salary_runs", run_id))["status"] == "draft"
    refused = await door.call(SALARY_RUNS_REVERT, _run(run_id))
    assert (refused.code, refused.details) == ("SALARY_RUN_REVERT_NOT_REVIEW", {"current_status": "draft"})

  async def test_says_when_the_run_moved_on_between_the_check_and_the_write(self, door: Door, user: User) -> None:
    run_id = await insert_run(door.session, door.company_id, user.id, status="review")
    await skip_writes(door.session, "salary_runs")
    assert (await door.call(SALARY_RUNS_REVERT, _run(run_id))).code == "SALARY_RUN_STATUS_CHANGED"


class TestUnapprove:
  async def test_recalls_the_approval_and_names_the_declaration_it_deleted(self, door: Door, user: User, emitted: list[dict[str, Any]]) -> None:
    run_id = await insert_run(door.session, door.company_id, user.id, status="approved")
    agi_id = await agi(door.session, door.company_id, user, run_id, "generated")
    preview = (await door.call(SALARY_RUNS_UNAPPROVE, _run(run_id), dry_run=True)).preview
    assert (preview["would_change_status_to"], preview["would_delete_agi_declaration_id"]) == ("review", str(agi_id))
    assert ((await row(door.session, "salary_runs", run_id))["status"], emitted) == ("approved", [])

    data = (await door.call(SALARY_RUNS_UNAPPROVE, _run(run_id))).data
    assert data == {**_run(run_id), "status": "review", "deleted_agi_declaration_id": str(agi_id)}
    assert (await row(door.session, "salary_runs", run_id))["status"] == "review"
    assert await count(door.session, "SELECT count(*) FROM agi_declarations WHERE id = :id", id=agi_id) == 0
    assert len(emitted) == 1
    refused = await door.call(SALARY_RUNS_UNAPPROVE, _run(run_id))
    assert (refused.code, refused.details) == ("SALARY_RUN_UNAPPROVE_NOT_APPROVED", {"current_status": "review"})

  async def test_keeps_a_rejected_declaration_which_documents_the_rejection(self, door: Door, user: User) -> None:
    run_id = await insert_run(door.session, door.company_id, user.id, status="approved")
    agi_id = await agi(door.session, door.company_id, user, run_id, "rejected")
    assert (await door.call(SALARY_RUNS_UNAPPROVE, _run(run_id))).data["deleted_agi_declaration_id"] is None
    assert await count(door.session, "SELECT count(*) FROM agi_declarations WHERE id = :id", id=agi_id) == 1

  async def test_refuses_once_the_agi_is_filed(self, door: Door, user: User) -> None:
    run_id = await insert_run(door.session, door.company_id, user.id, status="approved")
    await agi(door.session, door.company_id, user, run_id, "submitted")
    refused = await door.call(SALARY_RUNS_UNAPPROVE, _run(run_id))
    assert (refused.code, refused.details["agi_status"]) == ("SALARY_RUN_UNAPPROVE_AGI_FILED", "submitted")
    assert (await row(door.session, "salary_runs", run_id))["status"] == "approved"


class TestAttachExpenseClaims:
  async def test_puts_every_open_claim_on_the_payslip_as_the_claim_says(self, door: Door, user: User) -> None:
    run_id = await insert_run(door.session, door.company_id, user.id, period_month=6, status="draft")
    employee = await insert_employee(door.session, door.company_id, user.id)
    body = {**_run(run_id), "employee_id": str(employee)}
    assert (await door.call(SALARY_RUNS_ATTACH_EXPENSE_CLAIMS, body)).code == "SALARY_RUN_EMPLOYEE_NOT_FOUND"
    await insert_run_employee(door.session, door.company_id, run_id, employee)
    assert (await door.call(SALARY_RUNS_ATTACH_EXPENSE_CLAIMS, body)).code == "SALARY_RUN_NO_OPEN_EXPENSE_CLAIMS"
    claim = await insert_claim(door.session, door.company_id, user, employee, description="Tågbiljett")
    lines = "SELECT count(*) FROM salary_line_items WHERE source_expense_claim_id = :claim"

    preview = (await door.call(SALARY_RUNS_ATTACH_EXPENSE_CLAIMS, body, dry_run=True)).preview
    assert (preview["claim_count"], float(preview["total_sek"]), preview["claims"][0]["expense_claim_id"]) == (1, 250.5, str(claim))
    assert await count(door.session, lines, claim=claim) == 0

    outcome = await door.call(SALARY_RUNS_ATTACH_EXPENSE_CLAIMS, body)
    (line,) = outcome.data.pop("lines")
    assert (outcome.created, outcome.data) == (True, {**body, "claim_count": 1, "total_sek": 250.5})
    stored = await row(door.session, "salary_line_items", line.pop("salary_line_id"))
    assert stored["source_expense_claim_id"] == claim
    assert line == {"expense_claim_id": str(claim), "description": stored["description"], "amount": 250.5, "account_number": "2820"}
    assert "Tågbiljett" in line["description"]

  async def test_refuses_a_run_past_draft(self, door: Door, user: User) -> None:
    run_id = await insert_run(door.session, door.company_id, user.id, status="review")
    outcome = await door.call(SALARY_RUNS_ATTACH_EXPENSE_CLAIMS, {**_run(run_id), "employee_id": str(uuid4())})
    assert outcome.code == "SALARY_RUN_LINE_NOT_DRAFT"
