"""Port of src/lib/operations/__tests__/operation-contract.test.ts: the contract every operation in the registry meets (api.operations.types).

An operation is defined once, but a few tables still have to know about it: the scope catalogue, the risk tiers, the approval vocabulary and
its messages, the v1 endpoints. These cases name exactly what is missing, so adding an operation is a matter of following its failures."""

import json
import re
from pathlib import Path
from typing import get_args

import pytest
from api.agent.risk_tiers import PendingOperationType
from api.api_keys.scope_catalog import DIRECT_WRITE_SCOPES, STAGING_SCOPES, TOOL_SCOPE_MAP
from api.common.zod import ZodModel
from api.operations.registry import ALL_OPERATIONS
from api.operations.types import Operation, OperationMcpBinding, OperationStage

WEB = Path(__file__).resolve().parents[6] / "apps/web/src"
LIST_ENDPOINTS = "src/lib/api/v1/registry.ts:listEndpoints"
OPERATION_RISK_TIERS = "src/lib/pending-operations/risk-tiers.ts:OPERATION_RISK_TIERS"
VOCABULARY = "web:apps/web/src/components/pending-operations/vocabulary.ts SINGLE_ACTION_WARNING_KEYS"

TOOLS: list[tuple[Operation, OperationMcpBinding]] = [(operation, operation.mcp) for operation in ALL_OPERATIONS if operation.mcp is not None]
STAGED: list[tuple[Operation, OperationStage]] = [(operation, tool.stage) for operation, tool in TOOLS if tool.stage is not None]
DIRECT = [(operation, tool) for operation, tool in TOOLS if tool.direct]


def messages(language: str) -> dict[str, str]:
  return json.loads((WEB / f"messages/{language}.json").read_text())["pending"]


def described(operation: Operation, tool: OperationMcpBinding) -> str:
  return tool.description if tool.description is not None else operation.docs.summary


def twice(names: list[str]) -> set[str]:
  return {name for name in names if names.count(name) > 1}


class TestTheContract:
  def test_has_unique_operation_ids_tool_names_and_pending_types(self) -> None:
    assert twice([operation.id for operation in ALL_OPERATIONS]) == set()
    assert twice([tool.name for _, tool in TOOLS]) == set()
    assert twice([stage.pending_type for _, stage in STAGED]) == set()

  def test_names_every_operation_resource_verb(self) -> None:
    assert [operation.id for operation in ALL_OPERATIONS if not re.fullmatch(r"[a-z][a-z0-9-]*(\.[a-z][a-z0-9-]*)+", operation.id)] == []

  def test_takes_a_json_object_as_input(self) -> None:
    assert [operation.id for operation in ALL_OPERATIONS if not issubclass(operation.input, ZodModel)] == []

  def test_maps_every_path_segment_to_an_input_field(self) -> None:
    for operation in ALL_OPERATIONS:
      if operation.http is None:
        continue
      fields = {field.alias or name for name, field in operation.input.model_fields.items()}
      for segment, field in operation.http.path_params.items():
        assert f":{segment}" in operation.http.path, operation.id
        assert field in fields, operation.id

  @pytest.mark.needs_stub(LIST_ENDPOINTS)
  def test_is_registered_in_the_v1_spec_under_its_scope(self) -> None:
    from api.public_v1.service import list_endpoints  # type: ignore[attr-defined]

    registered = {endpoint.operation: endpoint for endpoint in list_endpoints()}
    for operation in ALL_OPERATIONS:
      if operation.http is None:
        continue
      endpoint = registered.get(operation.id)
      assert endpoint is not None, f"{operation.id}: no v1 route"
      assert (endpoint.path, endpoint.scope) == (operation.http.path, operation.scope), operation.id

  def test_gates_every_mcp_tool_by_the_operation_scope(self) -> None:
    for operation, tool in TOOLS:
      assert TOOL_SCOPE_MAP.get(tool.name) == operation.scope, f"{tool.name}: TOOL_SCOPE_MAP"

  def test_stages_every_mcp_write_described_as_staging_within_the_description_budget(self) -> None:
    for operation, tool in TOOLS:
      if operation.kind != "write" or tool.direct:
        continue
      assert tool.stage is not None, f"{operation.id}: MCP writes stage unless they are direct"
      assert re.search(r"\bstage\b", described(operation, tool), re.I), operation.id
      assert len(described(operation, tool)) <= 280, operation.id

  def test_writes_directly_over_mcp_only_what_never_reaches_the_books_never_described_as_staging(self) -> None:
    for operation, tool in DIRECT:
      assert operation.kind == "write", operation.id
      assert tool.stage is None, f"{operation.id}: direct and stage are exclusive"
      assert operation.scope in DIRECT_WRITE_SCOPES, operation.id
      assert operation.scope not in STAGING_SCOPES, operation.id
      assert not re.search(r"\bstage", described(operation, tool), re.I), operation.id
      assert len(described(operation, tool)) <= 280, operation.id
    # Every operation under a direct scope is a read or a direct write: none of them stages.
    assert [operation.id for operation, _ in STAGED if operation.scope in DIRECT_WRITE_SCOPES] == []

  @pytest.mark.needs_stub("src/lib/operations/registry.ts:ALL_OPERATIONS")
  def test_the_direct_writes_are_the_forecasts_rows_and_the_firms_tasks(self) -> None:
    """Part of the case above: the liquidity forecast's rows (decision 2026-10-28) and the accounting firm's recurring tasks (#4166) come
    with agent.api.18."""
    assert sorted(operation.id for operation, _ in DIRECT) == [
      "byra-tasks.complete",
      "byra-tasks.create",
      "byra-tasks.remove",
      "byra-tasks.update",
      "cash-forecast-rows.cancel",
      "cash-forecast-rows.upsert-batch",
    ]

  def test_labels_every_pending_operation_type_in_both_languages_so_none_shows_its_raw_name(self) -> None:
    sv, en = messages("sv"), messages("en")
    types = get_args(PendingOperationType.__value__)
    assert len(types) > 200
    # OPERATION_LABEL_KEYS: the key is type_<pending type>.
    assert [type_ for type_ in types if not sv.get(f"type_{type_}") or not en.get(f"type_{type_}")] == []

  def test_declares_every_pending_type_with_a_consequence_sentence_in_both_languages_above_low_risk(self) -> None:
    sv, en = messages("sv"), messages("en")
    types = get_args(PendingOperationType.__value__)
    for operation, stage in STAGED:
      type_ = stage.pending_type
      assert type_ in types, operation.id
      if operation.risk != "low":
        for catalog in (sv, en):
          assert any(catalog[key] for key in catalog if key.startswith(f"warning_{type_}")), f"{type_}: pending.warning_{type_}"

  @pytest.mark.needs_stub(OPERATION_RISK_TIERS)
  def test_the_approval_is_tiered_like_the_operation(self) -> None:
    """Part of the case above: the tier table is agent.api.13's."""
    from api.agent.service import OPERATION_RISK_TIERS as tiers  # type: ignore[attr-defined]

    for operation, stage in STAGED:
      assert tiers.get(stage.pending_type) == operation.risk, f"{stage.pending_type}: OPERATION_RISK_TIERS"

  @pytest.mark.needs_stub(VOCABULARY)
  def test_the_approval_card_finds_the_consequence_sentence(self) -> None:
    """Part of the case above: the card's vocabulary is agent.web.04's."""
    source = (WEB / "components/pending-operations/vocabulary.ts").read_text()
    table = source.split("SINGLE_ACTION_WARNING_KEYS", 1)[1].split("\n}", 1)[0]
    warnings = dict(re.findall(r"""^\s+(\w+):\s*['"](\w+)['"],$""", table, re.M))
    sv, en = messages("sv"), messages("en")
    for operation, stage in STAGED:
      if operation.risk == "low":
        continue
      key = warnings.get(stage.pending_type)
      assert key is not None, f"{stage.pending_type}: SINGLE_ACTION_WARNING_KEYS (risk {operation.risk})"
      assert sv.get(key), key
      assert en.get(key), key
