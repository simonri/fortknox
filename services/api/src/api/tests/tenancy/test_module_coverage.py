"""Port of src/lib/modules/__tests__/coverage.test.ts at the f55bc8614 pin (9 cases, 9 ported; 9 needs_stub).

Every operation and every v1 endpoint belongs to exactly one module, and the OpenAPI document says which. A new
operation with an unclaimed id prefix, or a v1 route under an unclaimed path segment, fails here until
api.companies.modules.manifest names its module.

Every case reads a registry its owner has not ported yet (needs_stub, stubs/tenancy.csv): the operations registry
(agent) and the v1 endpoint registry with its OpenAPI document (public_api). The registries are imported inside the
test bodies, so the cases collect before the owners land; wave 7 points the imports at the owners' names.
"""

from typing import Any

import pytest
from api.companies.modules.manifest import MODULES
from api.companies.modules.resolve import get_module, module_for_operation_id, module_for_v1_path

ALL_OPERATIONS = "src/lib/operations/registry.ts:ALL_OPERATIONS"
OPERATIONS = "src/lib/operations/registry.ts:OPERATIONS"
LIST_ENDPOINTS = "src/lib/api/v1/registry.ts:listEndpoints"
ENDPOINT_MODULE = "src/lib/api/v1/registry.ts:endpointModule"
GENERATE_OPEN_API_SPEC = "src/lib/api/v1/registry.ts:generateOpenApiSpec"


def all_operations() -> list[Any]:
  from api.agent.service import ALL_OPERATIONS as operations  # type: ignore[attr-defined]

  return list(operations)


def served_operations() -> list[Any]:
  from api.agent.service import OPERATIONS as operations  # type: ignore[attr-defined]

  return list(operations)


def list_endpoints() -> list[Any]:
  from api.public_v1.service import list_endpoints as endpoints  # type: ignore[attr-defined]

  return list(endpoints())


def endpoint_module(endpoint: Any) -> str | None:
  from api.public_v1.service import endpoint_module as resolve  # type: ignore[attr-defined]

  return resolve(endpoint)


def open_api_spec() -> dict[str, Any]:
  from api.public_v1.service import generate_open_api_spec

  return generate_open_api_spec("https://unit.test")


def spec_operations(spec: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
  return [(f"{method.upper()} {path}", op) for path, item in spec["paths"].items() for method, op in item.items()]


class TestOperations:
  @pytest.mark.needs_stub(OPERATIONS)
  def test_reach_every_served_operation_through_all_operations_dark_ones_included(self) -> None:
    every = {op.id for op in all_operations()}
    assert [op.id for op in served_operations() if op.id not in every] == []

  @pytest.mark.needs_stub(ALL_OPERATIONS)
  def test_resolve_to_a_module_by_their_id_prefix(self) -> None:
    unresolved = [op.id for op in all_operations() if not module_for_operation_id(op.id)]
    assert unresolved == [], "add the prefix before the first dot to a module operation_prefixes in api.companies.modules.manifest"

  @pytest.mark.needs_stub(ALL_OPERATIONS)
  def test_live_under_a_v1_path_owned_by_the_same_module_as_their_id(self) -> None:
    mismatches = []
    for op in all_operations():
      if not op.http:
        continue
      by_id = module_for_operation_id(op.id)
      by_path = module_for_v1_path(op.http.path)
      if by_id != by_path:
        mismatches.append(f"{op.id} ({by_id}) at {op.http.path} ({by_path})")
    assert mismatches == []


class TestV1Endpoints:
  @pytest.mark.needs_stub(LIST_ENDPOINTS)
  def test_are_registered_the_route_loader_ran(self) -> None:
    assert len(list_endpoints()) > 100

  @pytest.mark.needs_stub(ENDPOINT_MODULE)
  def test_each_resolve_to_a_module(self) -> None:
    unresolved = [f"{e.method} {e.path}" for e in list_endpoints() if not endpoint_module(e)]
    assert unresolved == [], "claim the path segment in a module v1_segments in api.companies.modules.manifest"

  @pytest.mark.needs_stub(LIST_ENDPOINTS)
  def test_carry_their_operation_module_when_operation_backed_and_that_module_also_owns_the_path(self) -> None:
    backed = [e for e in list_endpoints() if e.module]
    assert len(backed) > 0
    for e in backed:
      assert e.module == module_for_operation_id(e.operation), f"{e.method} {e.path}"
      assert module_for_v1_path(e.path) == e.module, f"{e.method} {e.path}"


class TestOpenApiModuleTags:
  @pytest.mark.needs_stub(GENERATE_OPEN_API_SPEC)
  def test_tags_every_operation_with_exactly_one_module_mirrored_in_x_module(self) -> None:
    operations = spec_operations(open_api_spec())
    assert len(operations) == len(list_endpoints())
    for key, op in operations:
      tags = op.get("tags")
      assert tags is not None and len(tags) == 1, key
      mod = get_module(tags[0])
      assert mod is not None, f"{key}: {tags[0]}"
      assert op.get("x-module") == mod.id, key
      assert "x-jurisdictions" not in op, key

  @pytest.mark.needs_stub(GENERATE_OPEN_API_SPEC)
  def test_declares_each_used_module_once_as_a_top_level_experimental_tag_in_manifest_order(self) -> None:
    spec = open_api_spec()
    used = {op["tags"][0] for _key, op in spec_operations(spec)}
    assert [t["name"] for t in spec["tags"]] == [m.id for m in MODULES if m.id in used]
    for tag in spec["tags"]:
      mod = get_module(tag["name"])
      assert mod is not None
      assert tag["description"] == mod.summary
      assert tag["x-display-name"] == mod.name
      assert tag["x-experimental"] is True

  @pytest.mark.needs_stub(GENERATE_OPEN_API_SPEC)
  def test_tags_a_generated_and_a_hand_written_endpoint_as_their_module(self) -> None:
    paths = open_api_spec()["paths"]

    def op(path: str, method: str) -> dict[str, Any]:
      return paths[path][method]

    # Generated from the arsredovisning.* operations, under a ledger path segment.
    assert op("/api/v1/companies/{companyId}/fiscal-periods/{id}/arsredovisning/narrative", "post")["tags"] == ["year-end"]
    # Hand-written routes resolve by path.
    assert op("/api/v1/companies/{companyId}/fiscal-periods/{id}/arsredovisning/pdf", "get")["tags"] == ["year-end"]
    assert op("/api/v1/companies/{companyId}/invoices", "get")["tags"] == ["invoicing"]
    assert op("/api/v1/health", "get")["tags"] == ["platform"]
    assert op("/api/v1/companies/{companyId}/salary-runs", "get")["tags"] == ["payroll"]
