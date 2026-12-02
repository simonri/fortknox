"""Port of src/lib/api/__tests__/with-route-context-uuid-params.test.ts: malformed_uuid_param (api.common.uuid_params,
lib/api/uuid-params.ts ported early by platform.delta.02) and with_route_context's `uuid_params`, which answers a
route's own not-found for a path id that is not a uuid before the handler runs.

with_route_context takes `uuid_params` with lib/api/with-route-context.ts at the pin (platform.delta.03): those cases
are behind_pin until then. The routes that declare it arrive with their modules' delta chunks.
"""

import re
from pathlib import Path
from typing import Any

import pytest
from api.common.route_context import RouteContext, with_route_context
from api.common.structured_errors import get_error_entry
from api.common.uuid_params import MalformedUuidParam, malformed_uuid_param
from api.tests.platform.test_with_route_context import REQUEST_ID, Collaborators, collab, make_client  # noqa: F401 (fixtures)
from api.tests.port_manifest import behind_pin
from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

ROUTE_CONTEXT_AT_PIN = behind_pin("files", "src/lib/api/with-route-context.ts", "the uuid_params option")
ERRORS_AT_PIN = behind_pin("files", "src/lib/errors/structured-errors.ts", "ASSET_COMPONENT_NOT_FOUND is registered")
ROUTES_AT_PIN = behind_pin("files", "src/app/api/articles/[id]/route.ts", "the session routes declare uuid_params")

ASSET_ID = "7b0c1e2a-4d5f-4a6b-8c9d-0e1f2a3b4c5d"
COMPONENT_ID = "2f1e0d9c-8b7a-4c6d-9e5f-4a3b2c1d0e9f"
PATH = "/assets/{id}/components/{componentId}"
CODES = {"id": "ASSET_NOT_FOUND", "componentId": "ASSET_COMPONENT_NOT_FOUND"}


class TestMalformedUuidParam:
  def test_passes_every_declared_parameter_that_holds_a_uuid_in_either_case(self) -> None:
    assert malformed_uuid_param({"id": ASSET_ID, "componentId": COMPONENT_ID.upper()}, {"id": "A", "componentId": "B"}) is None

  def test_names_the_first_declared_parameter_that_is_not_a_uuid_with_its_code(self) -> None:
    assert malformed_uuid_param({"id": ASSET_ID, "componentId": "new"}, {"id": "A", "componentId": "B"}) == MalformedUuidParam(param="componentId", code="B")

  def test_judges_only_the_declared_parameters(self) -> None:
    assert malformed_uuid_param({"id": ASSET_ID, "year": "2026"}, {"id": "A"}) is None
    assert malformed_uuid_param({"id": "new"}, None) is None

  def test_counts_a_declared_parameter_the_request_lacks_or_a_catch_all_array_as_no_uuid(self) -> None:
    assert malformed_uuid_param({}, {"id": "A"}) == MalformedUuidParam(param="id", code="A")
    assert malformed_uuid_param(None, {"id": "A"}) == MalformedUuidParam(param="id", code="A")
    assert malformed_uuid_param({"id": [ASSET_ID]}, {"id": "A"}) == MalformedUuidParam(param="id", code="A")

  def test_refuses_the_other_spellings_postgres_would_also_read_as_a_uuid(self) -> None:
    # The canonical form is the one every id column and every link uses.
    assert malformed_uuid_param({"id": f"{{{ASSET_ID}}}"}, {"id": "A"}) is not None
    assert malformed_uuid_param({"id": ASSET_ID.replace("-", "")}, {"id": "A"}) is not None


def component_route(collab: Collaborators, **options: Any) -> Any:  # noqa: F811 (fixture)
  async def handler(request: Request, ctx: RouteContext, id: str, componentId: str) -> Response:  # noqa: A002 (the path parameters)
    collab.handler_calls.append(ctx)
    return JSONResponse({"data": {"ok": True, "id": id, "componentId": componentId}})

  return with_route_context("test.asset_component", uuid_params=CODES, **options)(handler)  # type: ignore[call-arg]


@ROUTE_CONTEXT_AT_PIN
class TestWithRouteContextUuidParams:
  @pytest.mark.asyncio
  async def test_answers_the_declared_not_found_before_the_handler_for_an_id_that_is_not_a_uuid(self, collab: Collaborators, make_client: Any) -> None:  # noqa: F811
    res = await make_client(PATH, component_route(collab)).get(f"/assets/new/components/{COMPONENT_ID}")
    body = res.json()
    assert res.status_code == 404
    assert body["error"]["code"] == "ASSET_NOT_FOUND"
    assert REQUEST_ID.match(body["error"]["requestId"])
    assert res.headers["x-request-id"] == body["error"]["requestId"]
    assert collab.handler_calls == []

  @ERRORS_AT_PIN
  @pytest.mark.asyncio
  async def test_answers_the_code_of_the_parameter_that_is_malformed(self, collab: Collaborators, make_client: Any) -> None:  # noqa: F811
    res = await make_client(PATH, component_route(collab)).get(f"/assets/{ASSET_ID}/components/new")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "ASSET_COMPONENT_NOT_FOUND"
    assert collab.handler_calls == []

  @pytest.mark.asyncio
  async def test_hands_uuids_to_the_handler_unchanged(self, collab: Collaborators, make_client: Any) -> None:  # noqa: F811
    res = await make_client(PATH, component_route(collab)).get(f"/assets/{ASSET_ID}/components/{COMPONENT_ID}")
    assert res.status_code == 200
    assert res.json()["data"] == {"ok": True, "id": ASSET_ID, "componentId": COMPONENT_ID}
    [ctx] = collab.handler_calls
    assert ctx.company_id is not None

  @pytest.mark.asyncio
  async def test_still_answers_401_first_to_a_caller_who_is_not_signed_in(self, collab: Collaborators, make_client: Any) -> None:  # noqa: F811
    collab.user = None
    res = await make_client(PATH, component_route(collab)).get("/assets/new/components/new")
    assert res.status_code == 401
    assert collab.handler_calls == []

  @pytest.mark.asyncio
  async def test_still_answers_the_role_gate_first_on_a_write_route(self, collab: Collaborators, make_client: Any) -> None:  # noqa: F811
    from api.auth import service as auth_service

    collab.write_result = auth_service.WritePermissionResult(ok=False, response=JSONResponse({"error": "viewer"}, status_code=403))
    res = await make_client(PATH, component_route(collab, require_write=True), "DELETE").delete(f"/assets/new/components/{COMPONENT_ID}")
    assert res.status_code == 403
    assert collab.handler_calls == []

  @pytest.mark.asyncio
  async def test_leaves_the_answers_of_the_handler_alone_its_own_failure_stays_a_500(self, collab: Collaborators, make_client: Any) -> None:  # noqa: F811
    # Only the parameter is judged. A uuid parse error from the handler's own work is a fault in our code and must not
    # read as a missing row.
    async def handler(request: Request, ctx: RouteContext, id: str, componentId: str) -> Response:  # noqa: A002 (the path parameters)
      return JSONResponse({"error": "invalid input syntax for type uuid"}, status_code=500)

    route = with_route_context("test.asset_component", uuid_params=CODES)(handler)  # type: ignore[call-arg]
    res = await make_client(PATH, route).get(f"/assets/{ASSET_ID}/components/{COMPONENT_ID}")
    assert res.status_code == 500


# A code the registry does not know answers INTERNAL_ERROR, a 500: the very answer the option exists to replace.
API_ROOT = Path(__file__).resolve().parents[2]
DECLARATION = re.compile(r"uuid_params\s*=\s*\{([^}]*)\}")
PAIR = re.compile(r"""['"](\w+)['"]\s*:\s*['"]([A-Z0-9_]+)['"]""")


def declared_codes() -> list[tuple[str, str, str]]:
  found: list[tuple[str, str, str]] = []
  for file in sorted(API_ROOT.rglob("*.py")):
    if "tests" in file.relative_to(API_ROOT).parts:
      continue
    for block in DECLARATION.findall(file.read_text(encoding="utf-8")):
      found.extend((str(file), param, code) for param, code in PAIR.findall(block))
  return found


class TestTheCodesTheSessionRoutesDeclare:
  @ROUTES_AT_PIN
  def test_finds_the_declarations(self) -> None:
    assert len(declared_codes()) > 0

  def test_declares_only_registered_404_codes(self) -> None:
    wrong = [(file, param, code) for file, param, code in declared_codes() if (entry := get_error_entry(code)) is None or entry.http_status != 404]
    assert wrong == []
