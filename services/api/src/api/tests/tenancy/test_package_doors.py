"""Port of src/lib/modules/__tests__/package-doors.test.ts at the f55bc8614 pin (12 cases, 12 ported; 7 needs_stub).

The guard behind "off closes the start paths only": every write door of a switchable package (dashboard routes,
extension routes, v1 endpoints, operations and the pending types approvals commit) is classified as start or continue
in api.companies.modules.package_doors, every start door is reached by a gate, and no continue door is caught by one.
The MCP server's own tools are checked by the MCP module's port of its package-doors test.

The cases that read only the door table run now. The ones that compare it with the registries of the doors themselves
wait for their owners (needs_stub, stubs/tenancy.csv): the dashboard route parity table, the operations registry and the
pending operation types (agent) and the v1 endpoint registry (public_api). The route context that asks the gate is
platform's and runs: every ported start route must be wrapped, and the case is an xfail while later waves' start routes
are still unported. Their registries are imported inside the test bodies, so the skipped cases collect before the owners land;
wave 7 points the imports at the owners' names. The TS case "matches each start route by its concrete path, and no
continue route at all" is split in two: its loop over the door table runs, its loop over every dashboard route waits.
"""

import re
from typing import Any

import pytest
from api.companies.modules.package_doors import (
  EXTENSION_PACKAGES,
  PACKAGE_DOORS,
  SESSION_SEGMENT_PACKAGES,
  package_for_session_route,
  packages_with_start_doors,
  start_package_for_key,
  start_package_for_pending_type,
  start_package_for_session_request,
  start_package_for_v1_endpoint,
)
from api.companies.modules.packages import PACKAGES, package_for_module
from api.companies.modules.resolve import module_for_operation_id, module_for_v1_path

SESSION_ROUTE_PARITY = "src/lib/operations/session-route-parity.ts:SESSION_ROUTE_PARITY"
ALL_OPERATIONS = "src/lib/operations/registry.ts:ALL_OPERATIONS"
PENDING_OPERATION_TYPES = "src/lib/pending-operations/risk-tiers.ts:PENDING_OPERATION_TYPES"
LIST_ENDPOINTS = "src/lib/api/v1/registry.ts:listEndpoints"

ROUTE_KEY = re.compile(r"^(POST|PUT|PATCH|DELETE) /api/")
EXT_PREFIX = "/api/extensions/ext/"

ENTRIES: list[tuple[str, str, str]] = [
  (pkg, key, kind) for pkg, doors in PACKAGE_DOORS.items() for kind, keys in (("start", doors.start), ("continue", doors.continue_)) for key in keys
]
CLASSIFIED: dict[str, tuple[str, str, str]] = {entry[1]: entry for entry in ENTRIES}


def is_v1_key(key: str) -> bool:
  return bool(ROUTE_KEY.match(key)) and " /api/v1/" in key


def is_session_key(key: str) -> bool:
  return bool(ROUTE_KEY.match(key)) and " /api/v1/" not in key


def concrete(key: str) -> tuple[str, str]:
  """A concrete request path for a route key: every :param becomes a sample value."""
  method, pattern = key.split(" ")
  return method, re.sub(r":[A-Za-z_]+\*?", "sample-0001", pattern)


def session_doors() -> list[str]:
  """Dashboard write routes that are user doors (machine endpoints are not)."""
  from api.agent.service import SESSION_ROUTE_PARITY as parity  # type: ignore[attr-defined]

  return [key for key, entry in parity.items() if entry["status"] != "machine"]


def all_operations() -> list[Any]:
  from api.agent.service import ALL_OPERATIONS as operations  # type: ignore[attr-defined]

  return list(operations)


def list_endpoints() -> list[Any]:
  from api.public_v1.service import list_endpoints as endpoints  # type: ignore[attr-defined]

  return list(endpoints())


class TestPackageDoorClassification:
  def test_classifies_every_door_once_with_a_well_formed_key(self) -> None:
    seen: dict[str, int] = {}
    for _, key, _ in ENTRIES:
      seen[key] = seen.get(key, 0) + 1
    assert [key for key, n in seen.items() if n > 1] == []
    malformed = [key for _, key, _ in ENTRIES if not ROUTE_KEY.match(key) and not re.match(r"^(op|mcp|pending):[a-z0-9_.-]+$", key)]
    assert malformed == []

  def test_names_a_start_door_for_every_switchable_package_and_only_for_those(self) -> None:
    switchable = sorted(p.id for p in PACKAGES if p.switchable)
    assert sorted(PACKAGE_DOORS) == switchable
    assert sorted(packages_with_start_doors()) == switchable

  @pytest.mark.needs_stub(SESSION_ROUTE_PARITY)
  def test_places_every_dashboard_route_segment_and_every_extension_so_a_new_one_is_decided_before_it_ships(self) -> None:
    unplaced = []
    for key in session_doors():
      route_path = key[key.find(" ") + 1 :]
      if route_path.startswith(EXT_PREFIX):
        if route_path[len(EXT_PREFIX) :].split("/")[0] not in EXTENSION_PACKAGES:
          unplaced.append(key)
      elif route_path.split("/")[2] not in SESSION_SEGMENT_PACKAGES:
        unplaced.append(key)
    hint = "A dashboard route under a new /api/<segment> or a new extension: place it in SESSION_SEGMENT_PACKAGES or EXTENSION_PACKAGES"
    assert unplaced == [], f"{hint} (api.companies.modules.package_doors)."

  @pytest.mark.needs_stub(SESSION_ROUTE_PARITY)
  def test_classifies_every_dashboard_write_route_of_a_switchable_package_as_start_or_continue(self) -> None:
    missing = [key for key in session_doors() if package_for_session_route(key) is not None and key not in CLASSIFIED]
    assert missing == [], (
      "A write route of a switchable package with no decision: add it to PACKAGE_DOORS as start (refused while the package is off) or continue."
    )

  @pytest.mark.needs_stub(LIST_ENDPOINTS)
  def test_classifies_every_v1_write_endpoint_of_a_switchable_package_an_operation_door_by_its_operation(self) -> None:
    operation_ids = {op.id for op in all_operations()}
    missing: list[str] = []
    for endpoint in list_endpoints():
      if endpoint.method == "GET":
        continue
      module_id = endpoint.module or module_for_v1_path(endpoint.path)
      pkg = package_for_module(module_id) if module_id else None
      if not pkg or pkg == "bookkeeping":
        continue
      key = f"op:{endpoint.operation}" if endpoint.operation in operation_ids else f"{endpoint.method} {endpoint.path}"
      if key not in CLASSIFIED:
        missing.append(key)
    assert missing == []

  @pytest.mark.needs_stub(ALL_OPERATIONS)
  def test_classifies_every_write_operation_of_a_switchable_package(self) -> None:
    missing = []
    for op in all_operations():
      if op.kind != "write":
        continue
      module_id = module_for_operation_id(op.id)
      pkg = package_for_module(module_id) if module_id else None
      if pkg is not None and pkg != "bookkeeping" and f"op:{op.id}" not in CLASSIFIED:
        missing.append(op.id)
    assert missing == []

  @pytest.mark.needs_stub(PENDING_OPERATION_TYPES)
  def test_has_no_stale_entry_every_key_names_a_live_door(self) -> None:
    from api.agent.service import PENDING_OPERATION_TYPES as pending_operation_types  # type: ignore[attr-defined]

    session_keys = set(session_doors())
    v1_keys = {f"{e.method} {e.path}" for e in list_endpoints()}
    operation_ids = {op.id for op in all_operations()}
    pending_types = set(pending_operation_types)

    def stale(key: str) -> bool:
      if is_session_key(key):
        return key not in session_keys
      if is_v1_key(key):
        return key not in v1_keys
      if key.startswith("op:"):
        return key[3:] not in operation_ids
      if key.startswith("pending:"):
        return key[8:] not in pending_types
      return False  # mcp: checked by the MCP server's own test

    assert [key for _, key, _ in ENTRIES if stale(key)] == []


class TestPackageStartGatesReachEveryStartDoor:
  def test_serves_every_start_dashboard_route_through_the_route_context_or_the_extension_dispatcher(self) -> None:
    import inspect

    from api.app import create_app
    from fastapi.routing import APIRoute

    def wrapped(route: APIRoute) -> bool:
      # with_route_context (api.common.route_context) is the wrapper that asks the gate; it adds route_session.
      return "route_session" in inspect.signature(route.endpoint).parameters

    routes = {(m, "/api" + re.sub(r"\{([A-Za-z_]+)(?::path)?\}", r":\1", r.path)): r for r in create_app().routes if isinstance(r, APIRoute) for m in r.methods}
    ungated: list[str] = []
    unported: list[str] = []
    for _, key, kind in ENTRIES:
      if kind != "start" or not is_session_key(key):
        continue
      method, route_path = key.split(" ")
      if route_path.startswith(EXT_PREFIX):
        continue  # the dispatcher gates by the route key
      route = routes.get((method, route_path))
      if route is None:
        unported.append(key)
      elif not wrapped(route):
        ungated.append(key)
    assert ungated == [], "a start route outside the route context would skip the gate"
    if unported:
      # The gate itself is platform's (with_route_context, at the pin); these start routes belong to modules of later
      # waves that have not ported them yet. The case turns green when the last of them lands wrapped.
      pytest.xfail(f"start routes not ported yet: {unported}")

  def test_matches_each_start_route_by_its_concrete_path_and_no_continue_route_at_all(self) -> None:
    for pkg, key, kind in ENTRIES:
      if not is_session_key(key):
        continue
      method, pathname = concrete(key)
      expected = pkg if kind == "start" else None
      assert start_package_for_session_request(method, pathname) == expected, key

  @pytest.mark.needs_stub(SESSION_ROUTE_PARITY)
  def test_matches_no_other_dashboard_route_bokforings_or_the_platforms(self) -> None:
    for key in session_doors():
      if key in CLASSIFIED and CLASSIFIED[key][2] == "start":
        continue
      method, pathname = concrete(key)
      assert start_package_for_session_request(method, pathname) is None, key

  @pytest.mark.needs_stub(LIST_ENDPOINTS)
  def test_reaches_every_start_v1_endpoint_and_operation_through_the_endpoint_the_v1_wrapper_gates(self) -> None:
    endpoints = list_endpoints()
    for endpoint in endpoints:
      if endpoint.method == "GET":
        continue
      via_op = start_package_for_key(f"op:{endpoint.operation}")
      via_path = start_package_for_key(f"{endpoint.method} {endpoint.path}")
      assert start_package_for_v1_endpoint(endpoint.method, endpoint.path, endpoint.operation) == (via_op or via_path), f"{endpoint.method} {endpoint.path}"
    # A start operation with a v1 binding is registered, so the v1 wrapper sees it.
    registered = {e.operation for e in endpoints}
    for op in all_operations():
      if start_package_for_key(f"op:{op.id}") and op.http:
        assert op.id in registered, op.id

  @pytest.mark.needs_stub(ALL_OPERATIONS)
  def test_refuses_at_approval_every_pending_type_a_start_operation_stages_and_no_other_operation_type(self) -> None:
    for op in all_operations():
      pending_type = op.mcp.stage.pending_type if op.mcp and op.mcp.stage else None
      if not pending_type:
        continue
      assert start_package_for_pending_type(pending_type, op.id) == start_package_for_key(f"op:{op.id}"), op.id

  def test_never_gates_bokforing_the_platform_or_the_switch_itself(self) -> None:
    for key in (
      "POST /api/bookkeeping/journal-entries",
      "POST /api/transactions/:id/categorize",
      "POST /api/pending-operations/:id/commit",
      "POST /api/documents",
    ):
      method, pathname = concrete(key)
      assert start_package_for_session_request(method, pathname) is None, key
    assert start_package_for_pending_type("enable_package") is None
    assert start_package_for_pending_type("disable_package") is None
    assert start_package_for_pending_type("create_voucher") is None
