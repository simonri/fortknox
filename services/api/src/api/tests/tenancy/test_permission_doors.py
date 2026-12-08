"""Port of src/lib/permissions/__tests__/doors.test.ts at the f55bc8614 pin (20 cases, 20 ported; 13 wait in full on needs_stub, 3 are split).

The door catalog's guard: every session write route, operation, v1 endpoint and pending type is classified exactly
once, and every entry of the tables names a live door it changes the class of. The MCP server's tools are checked by
the MCP module's port of its permission-doors test.

The cases that read only the door tables run now. The ones that compare them with the registries of the doors
themselves wait for their owners (needs_stub, stubs/tenancy.csv): the dashboard route parity table, the operations
registry, the pending operation types and their risk tiers (agent) and the v1 endpoint registry (public_api). Their
registries are imported inside the test bodies, so the skipped cases collect before the owners land; wave 7 points the
imports at the owners' names. Three TS cases mix a table read with a registry read; each is split in two, its table
half running now: "needs a person with settings to switch a package" (create_grant runs, enable_package waits) and the
two Bolaget cases (the session routes run, the operations wait). The table values themselves are pinned to the TS by
tests/parity/tenancy/test_parity_permission_doors.py.
"""

import re
from dataclasses import dataclass
from typing import Any, Literal

import pytest
from api.api_keys.scope_catalog import ALL_SCOPES
from api.companies.member_permissions import doors
from api.companies.member_permissions.catalog import is_permission
from api.companies.member_permissions.doors import (
  OPERATION_DOORS,
  PENDING_APPROVAL_DOORS,
  PENDING_TYPE_DOORS,
  SCOPE_DOORS,
  SESSION_DOOR_RULES,
  V1_DOORS,
  DoorClass,
  DoorRule,
  DoorSpec,
  OutsideDoor,
  is_api_key_scope,
  is_outside_door,
  operation_door,
  pending_type_door,
  scope_door_spec,
  session_request_door,
  session_route_door,
  session_rule_for_key,
  v1_endpoint_door,
)

SESSION_ROUTE_PARITY = "src/lib/operations/session-route-parity.ts:SESSION_ROUTE_PARITY"
ALL_OPERATIONS = "src/lib/operations/registry.ts:ALL_OPERATIONS"
OPERATION_FOR_PENDING_TYPE = "src/lib/operations/registry.ts:operationForPendingType"
PENDING_OPERATION_TYPES = "src/lib/pending-operations/risk-tiers.ts:PENDING_OPERATION_TYPES"
OPERATION_RISK_TIERS = "src/lib/pending-operations/risk-tiers.ts:OPERATION_RISK_TIERS"
LIST_ENDPOINTS = "src/lib/api/v1/registry.ts:listEndpoints"


def session_routes() -> list[str]:
  """Dashboard write routes that are user doors (machine endpoints answer to a secret or a signature, not a role)."""
  from api.agent.service import SESSION_ROUTE_PARITY as parity  # type: ignore[attr-defined]

  return [key for key, entry in parity.items() if entry["status"] != "machine"]


def all_operations() -> list[Any]:
  from api.agent.service import ALL_OPERATIONS as operations  # type: ignore[attr-defined]

  return list(operations)


def operations_by_id() -> dict[str, Any]:
  return {op.id: op for op in all_operations()}


def operation_for_pending_type(pending_type: str) -> Any:
  from api.agent.service import operation_for_pending_type as lookup  # type: ignore[attr-defined]

  return lookup(pending_type)


def pending_operation_types() -> list[str]:
  from api.agent.service import PENDING_OPERATION_TYPES as types  # type: ignore[attr-defined]

  return list(types)


def list_endpoints() -> list[Any]:
  from api.public_v1.service import list_endpoints as endpoints  # type: ignore[attr-defined]

  return list(endpoints())


def concrete(key: str) -> tuple[str, str]:
  """A concrete request path for a route key: every :param becomes a sample value."""
  method, pattern = key.split(" ")
  return method, re.sub(r":[A-Za-z_]+\*?", "sample-0001", pattern)


def same_spec(a: DoorSpec, b: DoorSpec | None) -> bool:
  return b is not None and a.permission == b.permission and a.effect == b.effect and a.or_permission == b.or_permission


def well_formed(rule: DoorRule) -> bool:
  if is_outside_door(rule):
    return True
  assert isinstance(rule, DoorClass)
  return is_permission(rule.permission) and (rule.or_permission is None or is_permission(rule.or_permission))


def door_of(key: str) -> DoorClass:
  door = session_route_door(key)
  assert isinstance(door, DoorClass), key
  return door


class TestSessionRoutes:
  def test_writes_every_rule_as_a_path_under_api_with_an_optional_write_method(self) -> None:
    malformed = [key for key in SESSION_DOOR_RULES if not re.fullmatch(r"((POST|PUT|PATCH|DELETE) )?/api(/[^\s/]+)+", key)]
    assert malformed == []

  @pytest.mark.needs_stub(SESSION_ROUTE_PARITY)
  def test_classifies_every_dashboard_write_route(self) -> None:
    routes = session_routes()
    missing = [key for key in routes if session_route_door(key) is None]
    assert missing == [], "A dashboard write route with no door: add a rule to SESSION_DOOR_RULES (api.companies.member_permissions.doors)."
    for key in routes:
      door = session_route_door(key)
      assert door is not None and well_formed(door), key

  @pytest.mark.needs_stub(SESSION_ROUTE_PARITY)
  def test_has_no_stale_rule_each_one_classifies_at_least_one_live_route(self) -> None:
    used = {session_rule_for_key(key) for key in session_routes()}
    stale = [rule for rule in SESSION_DOOR_RULES if rule not in used]
    assert stale == [], "SESSION_DOOR_RULES entries that classify no route: delete them."

  @pytest.mark.needs_stub(SESSION_ROUTE_PARITY)
  def test_classifies_a_concrete_request_as_its_route_key(self) -> None:
    for key in session_routes():
      method, pathname = concrete(key)
      assert session_request_door(method, pathname) == session_route_door(key), key

  def test_puts_the_approval_doors_outside_decided_per_staged_operation(self) -> None:
    for key in ("POST /api/pending-operations/:id/commit", "POST /api/pending-operations/bulk-commit"):
      assert session_route_door(key) == OutsideDoor("approval")

  @pytest.mark.needs_stub(SESSION_ROUTE_PARITY)
  def test_stages_where_a_member_asks_and_an_owner_or_admin_decides_and_nowhere_else(self) -> None:
    staging = [key for key in session_routes() if isinstance(door := session_route_door(key), DoorClass) and door.stageable]
    assert sorted(staging) == ["POST /api/grants/:id/revoke", "POST /api/packages/:packageId"]


class TestOperations:
  @pytest.mark.needs_stub(ALL_OPERATIONS)
  def test_classifies_every_operation(self) -> None:
    operations = all_operations()
    assert [op.id for op in operations if operation_door(op) is None] == []
    for op in operations:
      door = operation_door(op)
      assert door is not None and well_formed(door), op.id

  @pytest.mark.needs_stub(ALL_OPERATIONS)
  def test_reads_in_every_read_operation_and_stages_exactly_the_writes_that_stage_over_mcp(self) -> None:
    for op in all_operations():
      door = operation_door(op)
      assert door is not None, op.id
      if op.kind == "read":
        assert door.effect == "read", op.id
      assert door.stageable == (op.kind == "write" and op.mcp is not None and op.mcp.stage is not None), op.id

  @pytest.mark.needs_stub(ALL_OPERATIONS)
  def test_has_no_stale_or_redundant_operation_doors_entry(self) -> None:
    by_id = operations_by_id()
    assert [op_id for op_id in OPERATION_DOORS if op_id not in by_id] == []
    redundant = [
      op_id for op_id, entry in OPERATION_DOORS.items() if op_id in by_id and same_spec(entry, scope_door_spec(by_id[op_id].scope, by_id[op_id].kind == "read"))
    ]
    assert redundant == [], "an entry equal to its scope default: delete it"


class TestV1Endpoints:
  @pytest.mark.needs_stub(LIST_ENDPOINTS)
  def test_classifies_every_v1_endpoint_an_operation_door_by_its_operation(self) -> None:
    by_id = operations_by_id()
    missing: list[str] = []
    for endpoint in list_endpoints():
      door = v1_endpoint_door(endpoint, by_id.get(endpoint.operation))
      if door is None:
        missing.append(f"{endpoint.method} {endpoint.path}")
      else:
        assert well_formed(door), endpoint.path
    assert missing == []

  @pytest.mark.needs_stub(LIST_ENDPOINTS)
  def test_has_no_stale_or_redundant_v1_doors_entry_each_names_a_hand_written_endpoint_whose_default_it_changes(self) -> None:
    by_id = operations_by_id()
    hand_written = {f"{e.method} {e.path}": e for e in list_endpoints() if e.operation not in by_id}
    stale = [key for key in V1_DOORS if key not in hand_written]
    assert stale == [], "V1_DOORS names an operation door or a missing endpoint"
    redundant = []
    for key, entry in V1_DOORS.items():
      e = hand_written.get(key)
      if e is None or isinstance(entry, OutsideDoor) or not is_api_key_scope(e.scope):
        continue
      if same_spec(entry, scope_door_spec(e.scope, e.method == "GET")):
        redundant.append(key)
    assert redundant == []

  @pytest.mark.needs_stub(LIST_ENDPOINTS)
  def test_stages_a_hand_written_endpoint_only_where_it_supports_stage_mode(self) -> None:
    by_id = operations_by_id()
    for endpoint in list_endpoints():
      if endpoint.operation in by_id:
        continue
      door = v1_endpoint_door(endpoint)
      if isinstance(door, DoorClass):
        assert door.stageable == (endpoint.stage_supported is True), endpoint.path


def staged_types() -> set[str]:
  return {str(op.mcp.stage.pending_type) for op in all_operations() if op.mcp is not None and op.mcp.stage is not None}


class TestPendingOperationTypes:
  @pytest.mark.needs_stub(PENDING_OPERATION_TYPES)
  @pytest.mark.needs_stub(OPERATION_FOR_PENDING_TYPE)
  def test_classifies_every_pending_type_exactly_once_by_its_operation_or_in_pending_type_doors(self) -> None:
    staged = staged_types()
    missing: list[str] = []
    twice: list[str] = []
    for pending_type in pending_operation_types():
      by_operation = pending_type in staged
      by_table = pending_type in PENDING_TYPE_DOORS
      if by_operation and by_table:
        twice.append(pending_type)
      if not by_operation and not by_table:
        missing.append(pending_type)
      door = pending_type_door(pending_type, operation_for_pending_type(pending_type))
      assert door is not None and door.stageable is True, pending_type
    assert missing == [], "a pending type no operation stages: add it to PENDING_TYPE_DOORS"
    assert twice == [], "a pending type an operation stages: delete it from PENDING_TYPE_DOORS"

  @pytest.mark.needs_stub(PENDING_OPERATION_TYPES)
  def test_has_no_stale_entry(self) -> None:
    live = set(pending_operation_types())
    assert [t for t in PENDING_TYPE_DOORS if t not in live] == []
    staged = staged_types()
    assert [t for t in PENDING_APPROVAL_DOORS if t not in staged] == [], "PENDING_APPROVAL_DOORS is for operation-staged types"

  @pytest.mark.needs_stub(OPERATION_RISK_TIERS)
  def test_has_a_risk_tier_for_every_classified_type_so_the_seam_can_ask_decide_about_high_risk(self) -> None:
    from api.agent.service import OPERATION_RISK_TIERS as tiers  # type: ignore[attr-defined]

    for pending_type in pending_operation_types():
      assert tiers.get(pending_type) is not None, pending_type

  @pytest.mark.needs_stub(OPERATION_FOR_PENDING_TYPE)
  def test_needs_a_person_with_settings_to_switch_a_package_whoever_asked_for_it(self) -> None:
    door = pending_type_door("enable_package", operation_for_pending_type("enable_package"))
    assert door is not None and door.permission == "settings"

  def test_needs_a_person_with_agents_autonomy_to_approve_a_grant(self) -> None:
    door = pending_type_door("create_grant")
    assert door is not None and door.permission == "agents.autonomy"


class TestScopeDefaults:
  def test_names_a_default_for_every_scope_but_approving(self) -> None:
    assert [scope for scope, door in SCOPE_DOORS.items() if door is None] == ["pending_operations:approve"]

  def test_names_a_door_for_every_scope_of_the_catalogue(self) -> None:
    # The TS's Record<ApiKeyScope, ...> made this a compile error; api.api_keys.scope_catalog may still lag the pin
    # (auth.delta.03), so the doors cover at least every scope it knows.
    assert [scope for scope in ALL_SCOPES if scope not in SCOPE_DOORS] == []


@dataclass(frozen=True)
class _Stage:
  pending_type: str


@dataclass(frozen=True)
class _Mcp:
  stage: _Stage | None


@dataclass(frozen=True)
class _Operation:
  id: str
  kind: Literal["read", "write"]
  scope: str
  mcp: _Mcp | None = None


@dataclass(frozen=True)
class _Endpoint:
  method: str
  path: str
  scope: str | None
  stage_supported: bool | None = None


class TestDoorLookups:
  """Python-only checks of the lookups the guard cases above run over the registries, on synthetic doors."""

  def test_an_operation_takes_its_table_entry_or_its_scope_default_and_stages_only_a_staged_write(self) -> None:
    staged = _Operation("fiscal-periods.create", "write", "companies:write", _Mcp(_Stage("x")))
    assert operation_door(staged) == DoorClass("periods", "ledger", True)
    assert operation_door(_Operation("invoices.list", "read", "invoices:read", _Mcp(_Stage("x")))) == DoorClass("bookkeeping.read", "read", False, "invoicing")
    assert operation_door(_Operation("x.write", "write", "transactions:write", _Mcp(None))) == DoorClass("bookkeeping.write", "ledger", False)
    assert operation_door(_Operation("x.approve", "write", "pending_operations:approve")) is None

  def test_a_hand_written_v1_endpoint_takes_its_table_entry_or_its_scope_default(self) -> None:
    assert v1_endpoint_door(_Endpoint("GET", "/api/v1/health", None)) == OutsideDoor("public")
    assert v1_endpoint_door(_Endpoint("GET", "/api/v1/companies/:companyId/webhooks", "webhooks:manage")) == DoorClass("bookkeeping.write", "read", False)
    assert v1_endpoint_door(_Endpoint("POST", "/api/v1/companies/:companyId/x", "transactions:write", True)) == DoorClass("bookkeeping.write", "ledger", True)
    assert v1_endpoint_door(_Endpoint("POST", "/api/v1/companies/:companyId/x", "nonsense:write")) is None
    operation = _Operation("fiscal-periods.create", "write", "companies:write")
    assert v1_endpoint_door(_Endpoint("GET", "/api/v1/health", None), operation) == DoorClass("periods", "ledger", False)

  def test_a_session_request_matches_any_segment_where_a_route_key_needs_a_param(self) -> None:
    assert session_route_door("POST /api/assets/abc/dispose") == DoorClass("bookkeeping.write", "record", False)
    assert session_request_door("post", "/api/assets/abc/dispose") == DoorClass("bookkeeping.write", "ledger", False)
    assert session_request_door("POST", "/api/nowhere") is None
    assert session_rule_for_key("POST /api/invoices/:id/send") == "/api/invoices"

  def test_a_literal_segment_beats_a_param_and_a_named_method_beats_none_then_the_first_rule_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
    # No pair of today's rules ties on length, so these weights of the score are checked on rules of their own.
    rules = {
      "/api/x/:id/go": DoorSpec("bookkeeping.read", "read"),
      "/api/x/fixed/go": DoorSpec("bookkeeping.write", "ledger"),
      "/api/y": DoorSpec("invoicing", "ledger"),
      "POST /api/y": DoorSpec("periods", "ledger"),
      "/api/z": DoorSpec("payroll.write", "ledger"),
      "/api/:any": DoorSpec("tax.prepare", "ledger"),
      "/api/w/:a": DoorSpec("settings", "record"),
      "/api/w/:b": DoorSpec("members", "record"),
    }
    monkeypatch.setattr(doors, "_PARSED_RULES", tuple(doors._parse(key, rule) for key, rule in rules.items()))
    assert session_request_door("POST", "/api/x/fixed/go") == DoorClass("bookkeeping.write", "ledger", False)
    assert session_request_door("POST", "/api/x/other/go") == DoorClass("bookkeeping.read", "read", False)
    assert session_request_door("POST", "/api/y") == DoorClass("periods", "ledger", False)
    assert session_request_door("PUT", "/api/y") == DoorClass("invoicing", "ledger", False)
    assert session_request_door("PUT", "/api/z") == DoorClass("payroll.write", "ledger", False)
    assert session_request_door("POST", "/api/w/q") == DoorClass("settings", "record", False)


class TestTheBolagetDoors:
  def test_keeps_the_ownership_and_signatory_registers_for_an_owner_or_admin_on_every_session_route(self) -> None:
    for key in (
      "POST /api/bolaget/share-register/events",
      "POST /api/bolaget/share-classes",
      "PATCH /api/bolaget/share-classes/:id",
      "POST /api/bolaget/roles",
      "POST /api/bolaget/roles/:id/end",
      "POST /api/bolaget/signatory-rules",
      "POST /api/bolaget/beneficial-owners/assessments",
      "PATCH /api/bolaget/people/:partyId",
      "PATCH /api/bolaget/settings",
    ):
      door = door_of(key)
      assert (door.permission, door.effect) == ("settings", "record"), key

  @pytest.mark.needs_stub(ALL_OPERATIONS)
  def test_keeps_the_ownership_and_signatory_registers_for_an_owner_or_admin_on_every_operation(self) -> None:
    by_id = operations_by_id()
    for op_id in (
      "share-register.events.create",
      "share-classes.create",
      "share-classes.update",
      "company-roles.create",
      "company-roles.end",
      "signatory-rules.set",
      "beneficial-owners.confirm",
    ):
      door = operation_door(by_id[op_id])
      assert door is not None and (door.permission, door.effect) == ("settings", "record"), op_id

  @pytest.mark.needs_stub(ALL_OPERATIONS)
  def test_lets_any_writer_keep_the_other_bolaget_records_on_every_operation_and_posts_only_through_the_ledger_doors(self) -> None:
    by_id = operations_by_id()
    for op_id in (
      "corporate-meetings.create",
      "corporate-meetings.update",
      "corporate-meetings.decisions.record",
      "corporate-meetings.hold",
      "dividends.create",
      "capital-changes.create",
      "k10-inputs.set",
      "owner-loans.create",
      "owner-loans.update",
      "owner-loans.set-interest",
      "agreements.create",
      "agreements.update",
      "agreements.end",
      "securities.create",
      "securities.update",
      "group-links.create",
      "group-links.update",
    ):
      door = operation_door(by_id[op_id])
      assert door is not None and (door.permission, door.effect) == ("bookkeeping.write", "record"), op_id
    for op_id in ("dividends.book", "dividends.pay", "shareholder-contributions.create", "capital-changes.book"):
      door = operation_door(by_id[op_id])
      assert door is not None and (door.permission, door.effect) == ("bookkeeping.write", "ledger"), op_id

  def test_lets_any_writer_keep_the_other_bolaget_records_on_the_session_routes_and_posts_only_through_the_ledger_doors(self) -> None:
    for key, effect in (
      ("POST /api/bolaget/meetings", "record"),
      ("POST /api/bolaget/capital/dividends", "record"),
      ("POST /api/bolaget/capital/dividends/:id/book", "ledger"),
      ("PUT /api/bolaget/owner-tax/k10/:year/owners/:partyId", "record"),
      ("POST /api/commitments/agreements", "record"),
    ):
      door = door_of(key)
      assert (door.permission, door.effect) == ("bookkeeping.write", effect), key

  def test_opens_a_persons_forecast_rows_with_the_same_door_as_forecast_write_not_the_tax_door_of_reports(self) -> None:
    for key in ("POST /api/reports/cash-forecast/rows", "POST /api/reports/cash-forecast/rows/:id/cancel"):
      door = door_of(key)
      assert (door.permission, door.effect, door.stageable) == ("bookkeeping.write", "housekeeping", False), key
    door = door_of("POST /api/reports/vat-declaration/filings")
    assert (door.permission, door.effect) == ("tax.prepare", "ledger")
