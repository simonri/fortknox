"""Ports of src/lib/collections/__tests__/start-step.test.ts (3) and the withdrawal fee cases of stages.test.ts."""

from datetime import UTC, datetime

from api.invoices.collections_stages import withdraw_fee_info
from api.invoices.collections_start_step import resolve_start_step, start_step_refusal_code, start_steps_for


class TestStartSteps:
  def test_offers_the_reminder_only_on_an_invoice_with_an_agreed_reminder_fee(self) -> None:
    assert start_steps_for(["reminder", "collection"], True) == ["reminder", "collection"]
    assert start_steps_for(["reminder", "collection"], False) == ["collection"]
    assert start_steps_for(["reminder"], False) == []

  def test_keeps_the_company_default_when_the_invoice_may_start_there_else_takes_the_first_allowed_step(self) -> None:
    assert resolve_start_step("reminder", ["reminder", "collection"]) == "reminder"
    assert resolve_start_step("reminder", ["collection"]) == "collection"
    assert resolve_start_step("collection", ["reminder", "collection"]) == "collection"
    assert resolve_start_step("reminder", []) is None

  def test_names_why_a_step_was_refused(self) -> None:
    assert start_step_refusal_code("reminder", False) == "COLLECTION_REMINDER_FEE_NOT_AGREED"
    assert start_step_refusal_code("reminder", True) == "COLLECTION_START_STEP_UNAVAILABLE"
    assert start_step_refusal_code("collection", False) == "COLLECTION_START_STEP_UNAVAILABLE"


class TestWithdrawFee:
  OPENED = "2026-10-01T08:00:00.000Z"

  def test_costs_nothing_within_the_free_days_and_may_cost_after_them(self) -> None:
    free = {"mayApply": False, "freeDays": 14, "freeUntil": "2026-10-15T08:00:00.000Z"}
    assert withdraw_fee_info(self.OPENED, 14, datetime(2026, 10, 15, 8, tzinfo=UTC)) == free
    assert withdraw_fee_info(self.OPENED, 14, datetime(2026, 10, 15, 8, 0, 1, tzinfo=UTC)) == {**free, "mayApply": True}

  def test_may_cost_when_the_free_days_or_the_start_are_unknown(self) -> None:
    now = datetime(2026, 10, 2, tzinfo=UTC)
    assert withdraw_fee_info(self.OPENED, None, now) == {"mayApply": True, "freeDays": None, "freeUntil": None}
    assert withdraw_fee_info("nope", 14, now) == {"mayApply": True, "freeDays": 14, "freeUntil": None}
