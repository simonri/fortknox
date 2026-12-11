"""tenancy.api.07 (part 2) against Node (fixtures from docs/port/tools/parity/record_tenancy_package_doors.py): the
package door table and every matcher over each door key, its concrete path and keys that are no door; the PACKAGE_OFF
refusal of every switchable package for both reasons; and the permission catalog."""

from typing import Any

from api.companies.member_permissions.catalog import PERMISSION_CATALOG, PERMISSIONS, permission_message_key
from api.companies.modules.package_doors import (
  EXTENSION_PACKAGES,
  PACKAGE_DOORS,
  SESSION_SEGMENT_PACKAGES,
  package_for_session_route,
  packages_with_start_doors,
  start_package_for_key,
  start_package_for_pending_type,
  start_package_for_session_request,
  start_package_for_tool,
  start_package_for_v1_endpoint,
)
from api.companies.modules.package_gate import package_off_refusal, package_off_tool_error


class TestPackageDoorsValues:
  def test_match_the_ts_field_for_field(self, parity_fixture) -> None:
    [case] = parity_fixture("tenancy/package_doors_values.expected.json.gz").cases
    expected = case.result
    assert {p: {"start": list(d.start), "continue": list(d.continue_)} for p, d in PACKAGE_DOORS.items()} == expected["PACKAGE_DOORS"]
    assert dict(SESSION_SEGMENT_PACKAGES) == expected["SESSION_SEGMENT_PACKAGES"]
    assert dict(EXTENSION_PACKAGES) == expected["EXTENSION_PACKAGES"]
    assert packages_with_start_doors() == expected["packagesWithStartDoors"]
    assert list(PERMISSIONS) == expected["PERMISSIONS"]
    assert {
      p: {"id": d.id, "labelKey": d.label_key, "descriptionKey": d.description_key, "agentMayHold": d.agent_may_hold} for p, d in PERMISSION_CATALOG.items()
    } == expected["PERMISSION_CATALOG"]
    assert [permission_message_key(p) for p in PERMISSIONS] == expected["messageKeys"]


class TestPackageDoorLookups:
  def test_match_every_matcher_over_the_door_keys_their_concrete_paths_and_keys_that_are_no_door(self, parity_fixture, assert_parity) -> None:
    def run(key: str, operation: str | None) -> dict[str, Any]:
      space = key.find(" ")
      method, path = (key[:space], key[space + 1 :]) if space >= 0 else (key, "")
      bare = key.removeprefix("op:").removeprefix("mcp:").removeprefix("pending:")
      return {
        "forKey": start_package_for_key(key),
        "forSessionRoute": package_for_session_route(key),
        "forSessionRequest": start_package_for_session_request(method, path),
        "forV1Endpoint": start_package_for_v1_endpoint(method, path, operation),
        "forTool": start_package_for_tool(bare, operation),
        "forPendingType": start_package_for_pending_type(bare, operation),
      }

    fixture = parity_fixture("tenancy/package_door_lookups.expected.json.gz")
    assert len(fixture.cases) > 1000
    assert_parity(run, fixture)


class TestPackageOffRefusal:
  def test_matches_the_refusal_and_its_tool_error_for_every_switchable_package_and_reason(self, parity_fixture, assert_parity) -> None:
    def run(package_id: Any, reason: Any) -> dict[str, Any]:
      built = package_off_refusal(package_id, reason)
      return {
        "refusal": {
          "code": built.code,
          "packageId": built.package_id,
          "messageSv": built.message_sv,
          "messageEn": built.message_en,
          "status": built.status,
          "details": dict(built.details),
        },
        "toolError": package_off_tool_error(built),
      }

    assert_parity(run, parity_fixture("tenancy/package_off_refusal.expected.json.gz"))
