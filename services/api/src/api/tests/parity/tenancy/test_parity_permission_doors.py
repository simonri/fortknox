"""tenancy.api.08 (part 1) against Node (fixtures from docs/port/tools/parity/record_tenancy_permission_doors.py): the
permission door tables in their order, the session door matchers over every rule, preset exception and hand-rolled gate
key with its concrete path, the operation, v1 and pending type doors over seeded synthetic doors, the preset
exceptions, the mandate derivation and the shadow's reading of a tool failure."""

from dataclasses import dataclass
from typing import Any, Literal

from api.companies.member_permissions.doors import (
  DOOR_SPECS,
  OPERATION_DOORS,
  OUTSIDE,
  PENDING_APPROVAL_DOORS,
  PENDING_TYPE_DOORS,
  SCOPE_DOORS,
  SESSION_DOOR_RULES,
  V1_DOORS,
  DoorClass,
  DoorSpec,
  OutsideDoor,
  _StagingSpec,
  operation_door,
  pending_type_door,
  scope_door_spec,
  session_request_door,
  session_route_door,
  session_rule_for_key,
  v1_endpoint_door,
)
from api.companies.member_permissions.mandate import MandateKey, derive_mandate
from api.companies.member_permissions.preset_exceptions import PRESET_EXCEPTIONS, preset_exception_for
from api.companies.member_permissions.shadow import today_from_tool_failure


def door_json(door: DoorSpec | DoorClass | OutsideDoor | _StagingSpec | None) -> dict[str, Any] | None:
  """A door as the TS object: orPermission only when set, stageable only on a class (or a staging spec)."""
  if door is None:
    return None
  if isinstance(door, OutsideDoor):
    return {"outside": door.outside}
  if isinstance(door, _StagingSpec):
    return {**(door_json(door.spec) or {}), "stageable": True}
  out: dict[str, Any] = {"effect": door.effect, "permission": door.permission}
  if door.or_permission is not None:
    out["orPermission"] = door.or_permission
  if isinstance(door, DoorClass):
    out["stageable"] = door.stageable
  return out


def entries(table: Any) -> list[list[Any]]:
  return [[key, door_json(value)] for key, value in table.items()]


class TestPermissionDoorValues:
  def test_match_the_ts_table_for_table_in_order(self, parity_fixture) -> None:
    [case] = parity_fixture("tenancy/permission_doors_values.expected.json.gz").cases
    expected = case.result
    assert entries(DOOR_SPECS) == expected["DOOR_SPECS"]
    assert [["newCompany" if k == "new_company" else k, v] for k, v in entries(OUTSIDE)] == expected["OUTSIDE"]
    assert entries(SCOPE_DOORS) == expected["SCOPE_DOORS"]
    assert entries(OPERATION_DOORS) == expected["OPERATION_DOORS"]
    assert entries(V1_DOORS) == expected["V1_DOORS"]
    assert entries(PENDING_TYPE_DOORS) == expected["PENDING_TYPE_DOORS"]
    assert entries(PENDING_APPROVAL_DOORS) == expected["PENDING_APPROVAL_DOORS"]
    assert entries(SESSION_DOOR_RULES) == expected["SESSION_DOOR_RULES"]
    assert [[e.id, list(e.routes), list(e.roles)] for e in PRESET_EXCEPTIONS] == expected["PRESET_EXCEPTIONS"]


def attempt(fn: Any) -> Any:
  try:
    return fn()
  except (IndexError, ValueError):
    return {"throws": "TypeError"}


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
  mcp: _Mcp | None


@dataclass(frozen=True)
class _Endpoint:
  method: str
  path: str
  scope: str | None
  stage_supported: bool | None


class TestPermissionDoorLookups:
  def test_match_the_session_matchers_over_every_key_and_its_concrete_path(self, parity_fixture, assert_parity) -> None:
    def run(key: str, method: str, pathname: str) -> dict[str, Any]:
      return {
        "rule": attempt(lambda: session_rule_for_key(key)),
        "route": attempt(lambda: door_json(session_route_door(key))),
        "request": door_json(session_request_door(method, pathname)),
      }

    assert_parity(run, parity_fixture("tenancy/permission_session_doors.expected.json.gz"))

  def test_match_the_operation_v1_and_pending_type_doors(self, parity_fixture, assert_parity) -> None:
    def run(op: dict[str, Any] | None, endpoint: dict[str, Any], pending_type: str) -> dict[str, Any]:
      operation = (
        _Operation(op["id"], op["kind"], op["scope"], (_Mcp(_Stage(op["stage"]) if op["stage"] is not None else None) if op["hasMcp"] else None))
        if op
        else None
      )
      v1 = _Endpoint(endpoint["method"], endpoint["path"], endpoint["scope"], endpoint["stageSupported"])
      return {
        "operation": door_json(operation_door(operation)) if operation else None,
        "v1": door_json(v1_endpoint_door(v1, operation)),
        "pending": door_json(pending_type_door(pending_type, operation)),
        "scopeRead": door_json(scope_door_spec(endpoint["scope"], True)),
        "scopeWrite": door_json(scope_door_spec(endpoint["scope"], False)),
      }

    assert_parity(run, parity_fixture("tenancy/permission_other_doors.expected.json.gz"))

  def test_match_the_preset_exception_lookup(self, parity_fixture, assert_parity) -> None:
    assert_parity(preset_exception_for, parity_fixture("tenancy/permission_preset_exception.expected.json.gz"))

  def test_match_the_mandate_derivation(self, parity_fixture, assert_parity) -> None:
    def run(key: dict[str, Any]) -> dict[str, Any]:
      derived = derive_mandate(MandateKey(key["kind"], key["scopes"], key.get("companyAccess")))
      return {"levels": [list(e) for e in derived.levels.items()], "highRiskToo": [list(e) for e in derived.high_risk_too.items()]}

    assert_parity(run, parity_fixture("tenancy/permission_mandate.expected.json.gz"))

  def test_match_the_reading_of_a_tool_failure(self, parity_fixture, assert_parity) -> None:
    class CodedError(Exception):
      def __init__(self, code: str) -> None:
        super().__init__("x")
        self.code = code

    def run(code: str | None, nested: bool, staging: bool) -> dict[str, Any]:
      err: object = Exception("plain") if code is None else {"error": {"code": code}} if nested else CodedError(code)
      today = today_from_tool_failure(err, staging)
      out: dict[str, Any] = {"outcome": today.outcome}
      if today.code is not None:
        out["code"] = today.code
      if today.by is not None:
        out["by"] = today.by
      return out

    assert_parity(run, parity_fixture("tenancy/permission_tool_failure.expected.json.gz"))
