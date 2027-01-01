# ruff: noqa: E501 (the operations' prose, verbatim)
"""Account dimension rule operations (port of src/lib/operations/dimension-rules.ts): which accounts require, pre-fill or pin a dimension
value (account_dimension_rules), the policy behind MANDATORY_DIMENSION_MISSING. The rules live in api.dimensions.rules_service, shared
with the dashboard's /dimensions/rules routes, and so are the request schemas."""

from typing import Annotated

from pydantic import Field

from api.common.api_schemas.journal import CreateAccountDimensionRuleSchema, ListDimensionRulesQuerySchema, UpdateAccountDimensionRuleSchema
from api.common.zod import RefineCtx, ZBool, ZInt, ZodModel, ZString, ZTrue, uuid, zod_refine
from api.dimensions import rules_service
from api.dimensions.rule_value import DimensionRuleType
from api.operations.types import (
  Fields,
  Operation,
  OperationContext,
  OperationDocs,
  OperationHttpBinding,
  OperationMcpBinding,
  OperationOutcome,
  OperationStage,
  fixed_title,
)

type _Uuid = Annotated[ZString, uuid()]
_RuleId = Annotated[_Uuid, Field(description="The rule id (account_dimension_rule_id from the rule list).")]


class RuleInput(ZodModel):
  account_dimension_rule_id: _RuleId


class UpdateRuleInput(UpdateAccountDimensionRuleSchema):
  account_dimension_rule_id: _RuleId

  @zod_refine
  def _sends_a_field(self) -> None:
    ctx = RefineCtx()
    if not self.model_fields_set - {"account_dimension_rule_id"}:
      ctx.add("Send at least one of rule_type, value_id, is_active.")
    ctx.done()


class RuleOutput(ZodModel):
  account_dimension_rule_id: _Uuid
  account_number: ZString
  dimension_id: _Uuid
  sie_dim_no: ZInt
  dimension_name: ZString
  rule_type: DimensionRuleType
  value_id: Annotated[_Uuid | None, Field(description="The dimension value a default or fixed rule applies; null for required.")]
  value_code: ZString | None
  value_name: ZString | None
  is_active: ZBool


class RulesOutput(ZodModel):
  rules: list[RuleOutput]


class WrittenRuleOutput(ZodModel):
  rule: RuleOutput


class DeletedRuleOutput(ZodModel):
  deleted: ZTrue
  account_dimension_rule_id: _Uuid


async def _list(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return await rules_service.list_account_dimension_rules(ctx, input_.get("account_number"))


async def _create(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return await rules_service.create_account_dimension_rule(ctx, input_, dry_run=dry_run)


async def _update(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  changes = {key: value for key, value in input_.items() if key != "account_dimension_rule_id"}
  return await rules_service.update_account_dimension_rule(ctx, input_["account_dimension_rule_id"], changes, dry_run=dry_run)


async def _delete(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return await rules_service.delete_account_dimension_rule(ctx, input_["account_dimension_rule_id"], dry_run=dry_run)


_RULE_TYPE_SV = {"required": "obligatorisk", "default": "förval", "fixed": "låst"}


def _create_title(input_: Fields, _preview: Fields | None = None) -> str:
  return f"Dimensionsregel för konto {input_['account_number']}: {_RULE_TYPE_SV.get(input_['rule_type'], input_['rule_type'])}"


_META = {"request_id": "req_…", "api_version": "2026-05-12"}
_RULE_EXAMPLE: Fields = {
  "account_dimension_rule_id": "5b7e…",
  "account_number": "4010",
  "dimension_id": "0e9c…",
  "sie_dim_no": 6,
  "dimension_name": "Projekt",
  "rule_type": "required",
  "value_id": None,
  "value_code": None,
  "value_name": None,
  "is_active": True,
}

DIMENSION_RULES_LIST = Operation(
  id="dimension-rules.list",
  kind="read",
  scope="reports:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="List the account dimension rules (required, default or fixed dimension per account).",
    description="Returns the company's per-account dimension policy, by account number: required (the account cannot be posted without a value for the dimension; the booking answers MANDATORY_DIMENSION_MISSING), default (the value is filled in on a line that has none) and fixed (the value always applies, over what the line says). Paused rules (is_active false) are listed too; they are not enforced.",
    use_when="A booking was refused with MANDATORY_DIMENSION_MISSING, or before posting to an account, to know which dimensions its lines need.",
    do_not_use_for="The dimensions and their values themselves (GET /dimensions).",
    pitfalls=(
      "account_number filters on one exact account: a STRING of 4 digits, \"4010\".",
      "A company without rules gets an empty list: dimensions are then never required.",
    ),
    example={"response": {"data": {"rules": [_RULE_EXAMPLE]}, "meta": _META}},
  ),
  input=ListDimensionRulesQuerySchema,
  output=RulesOutput,
  http=OperationHttpBinding(method="GET", path="/api/v1/companies/:companyId/dimensions/rules"),
  mcp=OperationMcpBinding(
    name="gnubok_list_dimension_rules",
    title="List Account Dimension Rules",
    description="List which accounts require a dimension (kostnadsställe, projekt) or pre-fill or pin a value: the policy behind MANDATORY_DIMENSION_MISSING. Filter by account_number.",
    keywords=(
      "dimensionsregel",
      "obligatorisk dimension",
      "kontoregel",
      "kräver projekt",
      "kräver kostnadsställe",
    ),
  ),
  run=_list,
)

DIMENSION_RULES_CREATE = Operation(
  id="dimension-rules.create",
  kind="write",
  scope="bookkeeping:write",
  risk="low",
  reversible=True,
  docs=OperationDocs(
    summary="Require, pre-fill or pin a dimension value on an account.",
    description="Adds a rule for one account and one dimension. required: posting the account without a value for the dimension is refused (MANDATORY_DIMENSION_MISSING), drafts may still be incomplete. default: value_id is filled in on a line of the account that carries no value for the dimension. fixed: value_id always applies, over what the line says. Takes effect for bookings from now on; posted verifikat are never changed. Idempotent. Dry-runnable.",
    use_when="Every booking on an account should carry a project or cost centre, or an account always belongs to the same one.",
    do_not_use_for="Tagging lines that are already posted: a rule only acts on bookings made after it.",
    pitfalls=(
      "required takes no value_id; default and fixed must name one (400 VALIDATION_ERROR otherwise).",
      "value_id must be an active value of that same dimension: 404 DIMENSION_VALUE_NOT_FOUND or 400 DIMENSION_VALUE_ARCHIVED.",
      "The account must be an active account in the chart: 404 ACCOUNT_NOT_FOUND.",
      "One rule per account and dimension: a second answers 409 DIMENSION_RULE_EXISTS; change the existing rule with PATCH instead.",
    ),
    example={
      "request": {"account_number": "4010", "dimension_id": "0e9c…", "rule_type": "required"},
      "response": {"data": {"rule": _RULE_EXAMPLE}, "meta": _META},
    },
  ),
  input=CreateAccountDimensionRuleSchema,
  output=WrittenRuleOutput,
  error_codes=(
    "DIMENSION_NOT_FOUND",
    "DIMENSION_VALUE_NOT_FOUND",
    "DIMENSION_VALUE_ARCHIVED",
    "ACCOUNT_NOT_FOUND",
    "DIMENSION_RULE_EXISTS",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/dimensions/rules"),
  mcp=OperationMcpBinding(
    name="gnubok_create_dimension_rule",
    title="Create Account Dimension Rule",
    description="Stage a rule that an account requires a dimension (e.g. projekt on 4010), or pre-fills (default) or pins (fixed) a value. Applies to bookings from approval on. One rule per account and dimension.",
    keywords=(
      "dimensionsregel",
      "kräv projekt",
      "kräv kostnadsställe",
      "förval dimension",
      "låst dimension",
    ),
    stage=OperationStage(pending_type="create_dimension_rule", title=_create_title),
  ),
  run=_create,
)

DIMENSION_RULES_UPDATE = Operation(
  id="dimension-rules.update",
  kind="write",
  scope="bookkeeping:write",
  risk="low",
  reversible=True,
  docs=OperationDocs(
    summary="Change, pause or resume an account dimension rule.",
    description="Sparse update of a rule: rule_type, value_id and is_active (false pauses the rule without losing it). The value rule holds for the rule as it will be: switching to required needs value_id null in the same call, switching to default or fixed needs a value. The account and the dimension of a rule are fixed: delete it and create another to move it. Idempotent. Dry-runnable.",
    use_when="A rule should apply another value, change type, or stop being enforced for a while.",
    do_not_use_for="Removing a rule for good (DELETE /dimensions/rules/{id}).",
    pitfalls=(
      "At least one of rule_type, value_id, is_active must be sent.",
      "A rule of another company answers 404 DIMENSION_RULE_NOT_FOUND.",
    ),
    example={
      "request": {"is_active": False},
      "response": {
        "data": {
          "rule": {
            "account_dimension_rule_id": "5b7e…",
            "account_number": "4010",
            "dimension_id": "0e9c…",
            "dimension_name": "Projekt",
            "is_active": False,
            "rule_type": "required",
            "sie_dim_no": 6,
            "value_code": None,
            "value_id": None,
            "value_name": None,
          }
        },
        "meta": _META,
      },
    },
  ),
  input=UpdateRuleInput,
  output=WrittenRuleOutput,
  error_codes=(
    "DIMENSION_RULE_NOT_FOUND",
    "DIMENSION_VALUE_NOT_FOUND",
    "DIMENSION_VALUE_ARCHIVED",
  ),
  http=OperationHttpBinding(method="PATCH", path="/api/v1/companies/:companyId/dimensions/rules/:id", path_params={"id": "account_dimension_rule_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_update_dimension_rule",
    title="Update Account Dimension Rule",
    description="Stage a change to an account dimension rule: its type, its value, or pausing it (is_active=false). Get the id from gnubok_list_dimension_rules.",
    keywords=(
      "ändra dimensionsregel",
      "pausa dimensionsregel",
    ),
    stage=OperationStage(pending_type="update_dimension_rule", title=fixed_title("Ändra dimensionsregel")),
  ),
  run=_update,
)

DIMENSION_RULES_DELETE = Operation(
  id="dimension-rules.delete",
  kind="write",
  scope="bookkeeping:write",
  risk="low",
  reversible=True,
  docs=OperationDocs(
    summary="Delete an account dimension rule.",
    description="Removes the rule: from then on the account neither requires nor fills in that dimension. Nothing booked changes. Pausing it instead keeps the configuration (PATCH is_active=false). Idempotent. Dry-runnable.",
    use_when="A rule no longer applies.",
    do_not_use_for="A short pause (PATCH is_active=false).",
    pitfalls=("A rule of another company, or one already deleted, answers 404 DIMENSION_RULE_NOT_FOUND.",),
    example={"response": {"data": {"account_dimension_rule_id": "5b7e…", "deleted": True}, "meta": _META}},
  ),
  input=RuleInput,
  output=DeletedRuleOutput,
  error_codes=("DIMENSION_RULE_NOT_FOUND",),
  http=OperationHttpBinding(method="DELETE", path="/api/v1/companies/:companyId/dimensions/rules/:id", path_params={"id": "account_dimension_rule_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_delete_dimension_rule",
    title="Delete Account Dimension Rule",
    description="Stage deleting an account dimension rule: the account stops requiring or filling in that dimension. Nothing booked changes. Pause it instead with gnubok_update_dimension_rule (is_active=false).",
    keywords=("ta bort dimensionsregel",),
    stage=OperationStage(pending_type="delete_dimension_rule", title=fixed_title("Ta bort dimensionsregel")),
  ),
  run=_delete,
)

DIMENSION_RULE_OPERATIONS: tuple[Operation, ...] = (DIMENSION_RULES_LIST, DIMENSION_RULES_CREATE, DIMENSION_RULES_UPDATE, DIMENSION_RULES_DELETE)
