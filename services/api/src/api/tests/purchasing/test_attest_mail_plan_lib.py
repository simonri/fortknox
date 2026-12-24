"""Port of src/lib/supplier-invoices/__tests__/attest-mail-plan.test.ts (13 cases): the byrå registers the client's
invoices, the client attests them. Kim is the client; Alex is the byrå's bookkeeper who registers."""

import dataclasses
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from api.supplier_invoices.attest_mail_plan import (
  AttestFollowUpRow,
  AttestMailCompany,
  AttestMailStanding,
  attest_mail_standing,
  attest_reminder_slot,
  attest_round_ready,
  plan_attest_follow_ups,
  plan_attest_requests,
)

POLICY: dict[str, Any] = {
  "enabled": True,
  "threshold_amount": Decimal(1000),
  "mode": "any",
  "attesters": ["kim", "robin"],
  "preparer_may_attest": False,
  "two_step_from_sek": None,
  "project_attesters": {},
  "substitutes": [],
  "updated_by": None,
  "updated_at": None,
}
COMPANY = AttestMailCompany(policy=POLICY, accounting_method="accrual", attesters={"alex", "kim", "robin"}, limits={}, attestations={})
STATE: dict[str, Any] = {
  "asked_at": "2026-10-31T09:00:00Z",
  "reminded_early_at": None,
  "reminded_last_at": None,
  "overdue_told_at": None,
  "blocked_told_at": None,
}


def company(*, policy: dict[str, Any] | None = None, **overrides: Any) -> AttestMailCompany:
  return dataclasses.replace(COMPANY, policy={**POLICY, **(policy or {})}, **overrides)


def invoice(invoice_id: str, **overrides: Any) -> dict[str, Any]:
  return {
    "id": invoice_id,
    "user_id": "alex",
    "status": "registered",
    "approved_at": None,
    "is_credit_note": False,
    "currency": "SEK",
    "total": Decimal(29625),
    "total_sek": None,
    "exchange_rate": None,
    "due_date": "2026-11-19",
    **overrides,
  }


def decided(user: str, decision: str, at: str = "2026-10-31T10:00:00Z") -> dict[str, Any]:
  return {"user_id": user, "decision": decision, "decided_at": at, "stage": "final", "on_behalf_of": None, "comment": None}


class TestRoundReady:
  NOW = datetime(2026, 10, 31, 12, tzinfo=UTC)

  def _ago(self, *minutes: int) -> list[datetime]:
    return [self.NOW - timedelta(minutes=m) for m in minutes]

  def test_waits_while_the_company_is_still_registering_then_sends_15_minutes_after_the_latest_one(self) -> None:
    assert attest_round_ready(self._ago(40, 10), self.NOW) is False
    assert attest_round_ready(self._ago(40, 15), self.NOW) is True
    assert attest_round_ready([], self.NOW) is False

  def test_still_sends_once_the_oldest_queued_invoice_has_waited_two_hours(self) -> None:
    assert attest_round_ready(self._ago(119, 1), self.NOW) is False
    assert attest_round_ready(self._ago(120, 1), self.NOW) is True


class TestPlanRequests:
  def test_asks_each_attester_once_about_all_the_invoices_of_the_round_soonest_due_first(self) -> None:
    plan = plan_attest_requests(company(), [invoice("kb", due_date="2026-11-19"), invoice("mf-1", due_date="2026-11-05")])
    assert plan.asks == {"kim": ["mf-1", "kb"], "robin": ["mf-1", "kb"]}
    assert plan.blocked == []

  def test_leaves_out_whoever_switched_the_mail_off_and_invoices_the_policy_does_not_govern_or_that_left_attest(self) -> None:
    plan = plan_attest_requests(
      company(opted_out={"robin"}),
      [
        invoice("waiting"),
        invoice("small", total=Decimal(999)),
        invoice("attested", approved_at="2026-10-31T10:00:00Z"),
        invoice("paid", status="paid"),
        invoice("credit", is_credit_note=True),
      ],
    )
    assert plan.asks == {"kim": ["waiting"]}
    assert plan_attest_requests(company(accounting_method="cash"), [invoice("waiting")]).asks == {}
    assert plan_attest_requests(company(policy={"enabled": False}), [invoice("waiting")]).asks == {}

  def test_tells_the_registrant_instead_when_nobody_can_attest(self) -> None:
    plan = plan_attest_requests(company(policy={"attesters": ["kim"]}), [invoice("by-kim", user_id="kim"), invoice("by-alex")])
    assert plan.blocked == ["by-kim"]
    assert plan.asks == {"kim": ["by-alex"]}
    own = plan_attest_requests(company(policy={"attesters": ["kim"], "preparer_may_attest": True}), [invoice("by-kim", user_id="kim")])
    assert own.asks == {"kim": ["by-kim"]}

  def test_asks_nobody_again_about_an_invoice_whose_latest_decision_is_a_rejection(self) -> None:
    rejected = company(attestations={"mf-1": [decided("kim", "rejected")]})
    plan = plan_attest_requests(rejected, [invoice("mf-1")])
    assert (plan.asks, plan.blocked) == ({}, [])
    assert attest_mail_standing(rejected, invoice("mf-1")) == AttestMailStanding("rejected")

  def test_asks_only_the_attesters_still_missing_under_mode_all(self) -> None:
    both = company(policy={"mode": "all"}, attestations={"mf-1": [decided("kim", "approved")]})
    assert plan_attest_requests(both, [invoice("mf-1")]).asks == {"robin": ["mf-1"]}


class TestReminderSlots:
  def test_reminds_3_days_before_and_the_day_before_each_once_never_on_the_day_of_the_request(self) -> None:
    today, asked = "2026-10-31", "2026-10-20"
    assert attest_reminder_slot("2026-11-04", today, STATE, asked) is None
    assert attest_reminder_slot("2026-11-03", today, STATE, asked) == "early"
    assert attest_reminder_slot("2026-11-02", today, STATE, asked) == "early"
    assert attest_reminder_slot("2026-11-01", today, STATE, asked) == "last"
    assert attest_reminder_slot("2026-10-31", today, STATE, asked) == "last"
    assert attest_reminder_slot("2026-10-30", today, STATE, asked) is None
    assert attest_reminder_slot("2026-11-03", today, {**STATE, "reminded_early_at": "2026-10-30T06:15:00Z"}, asked) is None
    assert attest_reminder_slot("2026-11-01", today, {**STATE, "reminded_last_at": "2026-10-31T06:15:00Z"}, asked) is None
    assert attest_reminder_slot("2026-11-01", today, STATE, today) is None
    assert attest_reminder_slot("2026-11-01", today, {**STATE, "asked_at": None}, None) is None

  def test_does_not_catch_up_a_reminder_whose_day_the_request_itself_fell_on(self) -> None:
    asked_on = "2026-10-31"
    assert attest_reminder_slot("2026-11-03", "2026-11-01", STATE, asked_on) is None
    assert attest_reminder_slot("2026-11-03", "2026-11-02", STATE, asked_on) == "last"
    assert attest_reminder_slot("2026-11-01", "2026-11-01", STATE, asked_on) is None


class TestPlanFollowUps:
  TODAY = "2026-10-31"

  def _row(self, inv: dict[str, Any], *, asked_on: str = "2026-10-20", **state: Any) -> AttestFollowUpRow:
    return AttestFollowUpRow(inv, {**STATE, **state}, asked_on)

  def test_reminds_the_attesters_about_what_falls_due_soon_one_list_per_attester(self) -> None:
    rows = [self._row(invoice(i, due_date=due)) for i, due in (("soon", "2026-11-03"), ("tomorrow", "2026-11-01"), ("later", "2026-11-19"))]
    plan = plan_attest_follow_ups(company(opted_out={"robin"}), rows, self.TODAY)
    assert plan.reminders == {"kim": ["tomorrow", "soon"]}
    # The slots are used up for everyone, also those who switched the mail off.
    assert (plan.early, plan.last) == (["soon"], ["tomorrow"])

  def test_tells_the_registrant_once_when_a_due_date_passes_after_the_attester_was_asked(self) -> None:
    rows = [
      self._row(invoice("passed", due_date="2026-10-25", status="overdue")),
      self._row(invoice("told", due_date="2026-10-25", status="overdue"), overdue_told_at="2026-10-26T06:15:00Z"),
    ]
    plan = plan_attest_follow_ups(company(), rows, self.TODAY)
    assert plan.overdue == ["passed"]
    assert plan.reminders == {}

  def test_says_nothing_about_an_invoice_that_was_already_overdue_when_it_was_asked_for(self) -> None:
    late = self._row(invoice("mf-1", due_date="2026-09-15", status="overdue"), asked_on="2026-10-31")
    assert plan_attest_follow_ups(company(), [late], "2026-11-01").overdue == []
    that_day = self._row(invoice("mf-2", due_date="2026-10-31", status="overdue"), asked_on="2026-10-31")
    assert plan_attest_follow_ups(company(), [that_day], "2026-11-01").overdue == ["mf-2"]

  def test_tells_the_registrant_once_when_nobody_can_attest_any_more_and_leaves_rejected_and_attested_invoices_alone(self) -> None:
    only_kim = company(policy={"attesters": ["kim"]}, attestations={"rejected": [decided("kim", "rejected", "2026-10-30T10:00:00Z")]})
    rows = [
      self._row(invoice("by-kim", user_id="kim", due_date="2026-11-01")),
      self._row(invoice("told", user_id="kim", due_date="2026-11-01"), blocked_told_at="2026-10-30T06:15:00Z"),
      self._row(invoice("rejected", due_date="2026-09-15", status="overdue")),
      self._row(invoice("attested", due_date="2026-11-01", approved_at="2026-10-30T10:00:00Z")),
    ]
    plan = plan_attest_follow_ups(only_kim, rows, self.TODAY)
    assert plan.blocked == ["by-kim"]
    assert (plan.overdue, plan.reminders, plan.early, plan.last) == ([], {}, [], [])
