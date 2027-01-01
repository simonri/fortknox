"""The risk of a staged operation, and the two names of its type. Ports of src/lib/pending-operations/__tests__/{risk-tiers (14),
tool-name (6)}.test.ts."""

from typing import Any

import pytest
from api.agent.pending.tool_name import operation_type_from_tool_name, tool_name_for_operation_type
from api.agent.risk_tiers import OPERATION_RISK_TIERS, get_risk_level, is_high_risk, requires_web_approval


class TestRiskLevel:
  @pytest.mark.parametrize(
    ("operation_types", "level"),
    [
      (("send_invoice", "mark_invoice_paid", "mark_invoice_sent"), "high"),
      (("close_period", "lock_period", "run_year_end", "import_sie", "set_opening_balances"), "high"),
      # Registers nothing in the books.
      (("create_customer",), "low"),
      # Bookings that can be undone.
      (("categorize_transaction", "match_transaction_invoice", "create_invoice", "uncategorize_transaction"), "medium"),
      # Any account and any amount the caller names.
      (("create_voucher", "correct_entry"), "high"),
      (("open_collection_case", "collection_case_action", "collections_daily_batch"), "high"),
    ],
  )
  def test_of_each_staged_type(self, operation_types: tuple[str, ...], level: str) -> None:
    for operation_type in operation_types:
      assert operation_type in OPERATION_RISK_TIERS
      assert (get_risk_level(operation_type), is_high_risk(operation_type)) == (level, level == "high"), operation_type

  def test_an_unknown_type_is_high(self) -> None:
    assert "totally_unknown_op" not in OPERATION_RISK_TIERS
    assert (get_risk_level("totally_unknown_op"), is_high_risk("totally_unknown_op")) == ("high", True)

  @pytest.mark.parametrize("operation_type", ["create_recurring_schedule", "update_recurring_schedule"])
  def test_a_schedule_that_sends_by_itself_is_high(self, operation_type: str) -> None:
    assert get_risk_level(operation_type) == "medium"
    assert (get_risk_level(operation_type, {"auto_send": True}), is_high_risk(operation_type, {"auto_send": True})) == ("high", True)
    # Only a literal true: a text is refused when the params are validated, and does not change the tier here.
    for params in ({}, {"auto_send": False}, {"auto_send": "true"}, {"auto_send": 1}):
      assert get_risk_level(operation_type, params) == "medium", params

  def test_auto_send_means_nothing_to_other_types(self) -> None:
    assert (get_risk_level("create_customer", {"auto_send": True}), get_risk_level("send_invoice", {"auto_send": False})) == ("low", "high")


class TestWebApproval:
  @pytest.mark.parametrize(
    ("operation_type", "params"),
    [
      ("open_collection_case", {"invoice_id": "x"}),
      ("collections_daily_batch", {"items": []}),
      ("collections_daily_batch", None),
      *(("collection_case_action", {"action": a}) for a in ("start", "approve_step", "confirm_not_paid", "contest_dispute", "approve_legal_action")),
      # Fails safe without an action.
      ("collection_case_action", {}),
      ("collection_case_action", None),
    ],
  )
  def test_what_escalates_a_claim_is_for_a_person_in_the_app(self, operation_type: str, params: dict[str, Any] | None) -> None:
    assert requires_web_approval(operation_type, params) is True

  def test_an_agent_may_approve_what_serves_the_case(self) -> None:
    for action in ("pause", "resume", "withdraw", "dispute", "already_paid", "decline_legal_action"):
      assert requires_web_approval("collection_case_action", {"action": action}) is False, action
    assert requires_web_approval("send_invoice", {"action": "start"}) is False


class TestToolName:
  def test_strips_the_prefix_and_passes_any_other_name_through(self) -> None:
    assert operation_type_from_tool_name("gnubok_categorize_transaction") == "categorize_transaction"
    assert operation_type_from_tool_name("gnubok_attach_document_to_transaction") == "attach_document_to_transaction"
    for name in ("categorize_transaction", "some_vendor_tool", "remember_fact"):
      assert operation_type_from_tool_name(name) == name

  def test_prefixes_a_type_once(self) -> None:
    assert tool_name_for_operation_type("create_voucher") == tool_name_for_operation_type("gnubok_create_voucher") == "gnubok_create_voucher"

  def test_every_staged_type_survives_the_trip(self) -> None:
    for operation_type in OPERATION_RISK_TIERS:
      assert operation_type_from_tool_name(tool_name_for_operation_type(operation_type)) == operation_type
