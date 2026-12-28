"""Port of src/lib/collections/__tests__/flags.test.ts."""

from itertools import product
from typing import Any, cast

import pytest
from api.invoices.collections_flags import (
  COLLECTIONS_OBLIGATION_PATHS,
  COLLECTIONS_START_PATHS,
  NO_COLLECTION_OBLIGATIONS,
  CollectionsConnectionFacts,
  CollectionsEnv,
  CollectionsGateFacts,
  collections_gate,
  collections_start_state,
  has_collection_obligations,
  is_delivery_start_operation,
  is_start_operation,
  read_collections_env,
)
from api.mcp.connect_collections_contract import COLLECTIONS_OPERATIONS, COLLECTIONS_START_ACTIONS, COLLECTIONS_START_OPERATIONS, CollectionsAction

COMPANY = "company-1"
ALLOWED = {"allowed": True}
DISABLED = {"allowed": False, "code": "COLLECTIONS_DISABLED", "status": 503}
CAPABILITY_REQUIRED = {"allowed": False, "code": "CAPABILITY_REQUIRED", "status": 403}
NOT_ACTIVE = {"allowed": False, "code": "COLLECTIONS_NOT_ACTIVE", "status": 409}
DARK = read_collections_env({})


def env(**overrides: Any) -> CollectionsEnv:
  base = {"enabled": True, "pilot": frozenset({COMPANY}), "ladderEnabled": True, "deliveryEnabled": True, "fakeAdapterRequested": False}
  return cast(CollectionsEnv, {**base, **overrides})


def connection(**overrides: Any) -> CollectionsConnectionFacts:
  base = {
    "route": "connect",
    "state": "active",
    "subStatus": None,
    "health": "ok",
    "distributionEnabled": True,
    "ladderMode": "staged",
    "displayName": "Acme Inkasso",
  }
  return cast(CollectionsConnectionFacts, {**base, **overrides})


def facts(**overrides: Any) -> CollectionsGateFacts:
  base = {"companyId": COMPANY, "capability": True, "connection": connection(), "obligations": NO_COLLECTION_OBLIGATIONS}
  return cast(CollectionsGateFacts, {**base, **overrides})


class TestReadCollectionsEnv:
  def test_is_fully_off_with_nothing_set(self) -> None:
    assert read_collections_env({}) == {
      "enabled": False,
      "pilot": frozenset(),
      "ladderEnabled": False,
      "deliveryEnabled": False,
      "fakeAdapterRequested": False,
    }

  def test_reads_the_switches_the_pilot_list_and_the_star(self) -> None:
    e = read_collections_env(
      {
        "COLLECTIONS_ENABLED": "true",
        "COLLECTIONS_PILOT_COMPANIES": " a , b,,",
        "COLLECTIONS_LADDER_ENABLED": "1",
        "COLLECTIONS_DELIVERY_ENABLED": "no",
      }
    )
    assert (e["enabled"], e["ladderEnabled"], e["deliveryEnabled"], e["pilot"]) == (True, True, False, {"a", "b"})
    assert read_collections_env({"COLLECTIONS_PILOT_COMPANIES": "*"})["pilot"] == "*"

  def test_never_asks_for_the_fake_adapter_in_production(self) -> None:
    assert read_collections_env({"COLLECTIONS_FAKE_ADAPTER": "1", "NODE_ENV": "development"})["fakeAdapterRequested"] is True
    assert read_collections_env({"COLLECTIONS_FAKE_ADAPTER": "1", "NODE_ENV": "production"})["fakeAdapterRequested"] is False


class TestStartPaths:
  @pytest.mark.parametrize("path", COLLECTIONS_START_PATHS)
  def test_answers_503_for_every_start_path_with_no_environment_set(self, path: Any) -> None:
    assert collections_gate(path, facts(), DARK) == DISABLED

  def test_needs_the_company_on_the_pilot_list_or_the_star(self) -> None:
    assert collections_gate("handover", facts(), env(pilot=frozenset({"other"}))) == DISABLED
    assert collections_gate("handover", facts(), env(pilot="*")) == ALLOWED

  def test_checks_the_capability_before_anything_touches_connect_activation_included(self) -> None:
    assert collections_gate("activation", facts(capability=False, connection=None), env()) == CAPABILITY_REQUIRED
    assert collections_gate("activation", facts(connection=None), env()) == ALLOWED

  def test_needs_an_active_connection_for_everything_but_activation_and_tool_discovery(self) -> None:
    connecting = facts(connection=connection(state="connecting", subStatus="in_review"))
    assert collections_gate("handover", connecting, env()) == NOT_ACTIVE
    assert collections_gate("tool_discovery", connecting, env()) == ALLOWED

  def test_gates_delivery_on_its_flag_and_the_company_opt_in_the_batch_on_its_flag_and_a_staged_ladder(self) -> None:
    assert collections_gate("delivery_send", facts(), env(deliveryEnabled=False)) == DISABLED
    assert collections_gate("delivery_methods", facts(connection=connection(distributionEnabled=False)), env()) == NOT_ACTIVE
    assert collections_gate("daily_batch", facts(), env(ladderEnabled=False)) == DISABLED
    assert collections_gate("daily_batch", facts(connection=connection(ladderMode="off")), env()) == NOT_ACTIVE
    assert collections_gate("ladder_settings", facts(connection=connection(ladderMode=None)), env()) == ALLOWED

  def test_lets_an_active_company_turn_delivery_on_before_it_has_opted_in_only_with_the_delivery_flag(self) -> None:
    opted_out = facts(connection=connection(distributionEnabled=False))
    assert collections_gate("delivery_settings", opted_out, env()) == ALLOWED
    assert collections_gate("delivery_settings", opted_out, env(deliveryEnabled=False)) == DISABLED
    connecting = facts(connection=connection(state="connecting", subStatus="in_review"))
    assert collections_gate("delivery_settings", connecting, env()) == NOT_ACTIVE


PILOTS: list[Any] = [frozenset(), frozenset({COMPANY}), "*"]
CONNECTIONS: list[CollectionsConnectionFacts | None] = [
  None,
  connection(state="connecting", subStatus="awaiting_terms"),
  connection(state="disconnected"),
  connection(distributionEnabled=False, ladderMode="off"),
  connection(),
]
BOOLS = (False, True)


class TestTheFlagsMatrix:
  def test_never_refuses_an_obligation_path_for_any_combination_of_the_ledger_gates(self) -> None:
    combinations = list(product(BOOLS, PILOTS, BOOLS, BOOLS, BOOLS, CONNECTIONS, (0, 1)))
    assert len(combinations) == 2 * 3 * 2 * 2 * 2 * 5 * 2
    for enabled, pilot, ladder, delivery, capability, conn, open_cases in combinations:
      e = env(enabled=enabled, pilot=pilot, ladderEnabled=ladder, deliveryEnabled=delivery)
      f = facts(capability=capability, connection=conn, obligations={**NO_COLLECTION_OBLIGATIONS, "openCases": open_cases})
      for path in COLLECTIONS_OBLIGATION_PATHS:
        assert collections_gate(path, f, e) == ALLOWED, (path, e, f)

  def test_with_every_start_gate_off_a_company_with_an_open_case_still_forwards_syncs_pauses_and_books(self) -> None:
    owed = {"openCases": 1, "unbookedCollectedPayments": 1, "unbookedSettlements": 1}
    lapsed = facts(capability=False, connection=connection(state="disconnected"), obligations=owed)
    for path in ("payment_forwarding", "case_sync", "case_pause", "settlement_booking", "collected_payment_booking"):
      assert collections_gate(cast(Any, path), lapsed, DARK) == ALLOWED, path
    for path in COLLECTIONS_START_PATHS:
      assert collections_gate(path, lapsed, DARK)["allowed"] is False, path

  @pytest.mark.parametrize("path", COLLECTIONS_START_PATHS)
  def test_allows_a_start_path_exactly_when_every_gate_says_yes(self, path: Any) -> None:
    for enabled, pilot, ladder, delivery, capability, conn in product(BOOLS, PILOTS, BOOLS, BOOLS, BOOLS, CONNECTIONS):
      active = conn is not None and conn["state"] == "active"
      expected = (
        enabled
        and (pilot == "*" or COMPANY in pilot)
        and capability
        and (path not in ("daily_batch", "ladder_settings") or ladder)
        and (path != "delivery_settings" or delivery)
        and (path not in ("delivery_send", "delivery_methods") or (delivery and active and conn is not None and conn["distributionEnabled"]))
        and (path != "daily_batch" or (active and conn is not None and conn["ladderMode"] == "staged"))
        and (path in ("activation", "tool_discovery", "customer_exclusion") or active)
      )
      e = env(enabled=enabled, pilot=pilot, ladderEnabled=ladder, deliveryEnabled=delivery)
      assert collections_gate(path, facts(capability=capability, connection=conn), e)["allowed"] is expected, (e, capability, conn)


class TestSandboxCompaniesOnTheFakeProvider:
  @staticmethod
  def outside_pilot(**overrides: Any) -> CollectionsEnv:
    return env(**{"pilot": frozenset({"other"}), **overrides})

  def test_start_without_the_paid_capability_and_outside_the_pilot_list_while_the_kill_switch_is_on(self) -> None:
    sandbox = facts(capability=False, sandbox=True, connection=None)
    assert collections_gate("activation", sandbox, self.outside_pilot()) == ALLOWED
    assert collections_start_state(sandbox, self.outside_pilot()) == "activate"
    active = facts(capability=False, sandbox=True, connection=connection(route="fake"))
    assert collections_gate("handover", active, self.outside_pilot()) == ALLOWED
    assert collections_start_state(active, self.outside_pilot()) == "ready"

  def test_never_pass_the_kill_switch_or_the_other_flags(self) -> None:
    sandbox = facts(capability=False, sandbox=True, connection=connection(route="fake"))
    for path in COLLECTIONS_START_PATHS:
      assert collections_gate(path, sandbox, DARK) == DISABLED, path
    assert collections_start_state(sandbox, DARK) == "hidden"
    assert collections_gate("daily_batch", sandbox, self.outside_pilot(ladderEnabled=False)) == DISABLED
    assert collections_gate("delivery_send", sandbox, self.outside_pilot(deliveryEnabled=False)) == DISABLED

  def test_a_row_on_the_real_provider_is_gated_like_any_company_sandbox_or_not(self) -> None:
    real = facts(capability=False, sandbox=True, connection=connection(route="connect"))
    assert collections_gate("handover", real, self.outside_pilot()) == DISABLED
    assert collections_gate("handover", real, env()) == CAPABILITY_REQUIRED
    assert collections_gate("activation", facts(capability=False, sandbox=False, connection=None), env()) == CAPABILITY_REQUIRED


class TestObligationsAndStartState:
  def test_counts_any_open_case_unbooked_collected_payment_or_unbooked_settlement(self) -> None:
    assert has_collection_obligations(NO_COLLECTION_OBLIGATIONS) is False
    assert has_collection_obligations({**NO_COLLECTION_OBLIGATIONS, "openCases": 1}) is True
    assert has_collection_obligations({**NO_COLLECTION_OBLIGATIONS, "unbookedCollectedPayments": 2}) is True
    assert has_collection_obligations({**NO_COLLECTION_OBLIGATIONS, "unbookedSettlements": 1}) is True

  def test_renders_hidden_upgrade_activate_or_ready(self) -> None:
    assert collections_start_state(facts(), DARK) == "hidden"
    assert collections_start_state(facts(capability=False), env()) == "upgrade"
    assert collections_start_state(facts(connection=None), env()) == "activate"
    assert collections_start_state(facts(), env()) == "ready"


class TestStartOperationsFollowTheContract:
  def test_classifies_collections_operations_and_actions(self) -> None:
    assert {op for op in COLLECTIONS_OPERATIONS if is_start_operation(op)} == set(COLLECTIONS_START_OPERATIONS)
    actions = CollectionsAction.__value__.__args__
    assert {action for action in actions if is_start_operation("caseAction", action)} == set(COLLECTIONS_START_ACTIONS)
    assert is_start_operation("cancelOnboarding") is False

  def test_classifies_delivery_operations(self) -> None:
    # @accounted/connect-contract's DELIVERY_OPERATIONS.
    assert [op for op in ("methods", "send", "status") if is_delivery_start_operation(op)] == ["methods", "send"]
