# ruff: noqa: E501 (the operations' prose, verbatim)
"""Dimension registry operations (port of src/lib/operations/dimensions.ts; SIE #DIM): the dimension itself, not its values, whose v1
routes are written by hand. The rules live in api.dimensions.registry_service."""

from typing import Annotated, Any

from pydantic import Field

from api.common.zod import OMIT, RefineCtx, ZBool, ZInt, ZodModel, ZString, ZTrue, gte, lte, max_len, min_len, trim, uuid, zod_refine
from api.dimensions import registry_service
from api.operations.types import (
  Fields,
  NoInput,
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
type _DimensionNumber = Annotated[ZInt, gte(1), lte(9999)]
_DimensionId = Annotated[_Uuid, Field(description="The dimension row id (from GET /dimensions), not its sie_dim_no.")]


class CreateDimensionInput(ZodModel):
  name: Annotated[ZString, trim(), min_len(1), max_len(60), Field(description='Display name, e.g. "Avdelning".')]
  sie_dim_no: Annotated[_DimensionNumber, Field(description="SIE dimension number. Omit for the next free number from 20.")] = OMIT
  resets_annually: Annotated[ZBool, Field(description="Whether balances reset each fiscal year. Default true.")] = OMIT
  parent_sie_dim_no: Annotated[_DimensionNumber | None, Field(description="Parent dimension number (#UNDERDIM).")] = None


class DimensionInput(ZodModel):
  dimension_id: _DimensionId


class UpdateDimensionInput(DimensionInput):
  name: Annotated[ZString, min_len(1), max_len(80)] = OMIT
  is_active: Annotated[ZBool, Field(description="false archives the dimension.")] = OMIT
  sort_order: Annotated[ZInt, gte(0)] = OMIT

  @zod_refine
  def _sends_a_field(self) -> None:
    ctx = RefineCtx()
    if not self.model_fields_set - {"dimension_id"}:
      ctx.add("Send at least one of name, is_active, sort_order.")
    ctx.done()


class DimensionOutput(ZodModel):
  id: _Uuid
  sie_dim_no: Annotated[ZInt, gte(1)]
  name: ZString
  parent_sie_dim_no: ZInt | None
  resets_annually: ZBool
  is_system: ZBool
  is_active: ZBool
  sort_order: ZInt


class DimensionValueOutput(ZodModel):
  id: _Uuid
  code: ZString
  name: ZString
  is_active: ZBool
  start_date: ZString | None
  end_date: ZString | None


class DimensionWithValuesOutput(DimensionOutput):
  values: list[DimensionValueOutput]


class DimensionsOutput(ZodModel):
  dimensions: list[DimensionWithValuesOutput]


class CreatedDimensionOutput(ZodModel):
  dimension: DimensionOutput


class DeletedDimensionOutput(ZodModel):
  deleted: ZTrue
  dimension_id: _Uuid


async def _list(ctx: OperationContext, _input: Fields, *, dry_run: bool) -> OperationOutcome:
  return await registry_service.list_dimensions(ctx)


async def _create(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return await registry_service.create_dimension(ctx, input_, dry_run=dry_run)


async def _update(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  changes: dict[str, Any] = {key: value for key, value in input_.items() if key != "dimension_id"}
  return await registry_service.update_dimension(ctx, input_["dimension_id"], changes, dry_run=dry_run)


async def _delete(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return await registry_service.delete_dimension(ctx, input_["dimension_id"], dry_run=dry_run)


def _create_title(input_: Fields, _preview: Fields | None = None) -> str:
  return f"Ny dimension: {input_['name']}"


_META = {"request_id": "req_…", "api_version": "2026-05-12"}
_DIMENSION_EXAMPLE: Fields = {
  "id": "3c1d…",
  "sie_dim_no": 20,
  "name": "Avdelning",
  "parent_sie_dim_no": None,
  "resets_annually": True,
  "is_system": False,
  "is_active": True,
  "sort_order": 100,
}

# dimensions:read is included in reports:read and invoices:read (crm#1548: tag invoice lines without reading the books).
DIMENSIONS_LIST = Operation(
  id="dimensions.list",
  kind="read",
  scope="dimensions:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="List dimensions (kostnadsställe/projekt) with their values.",
    description="Returns the company's dimension registry: SIE #DIM entries keyed by sie_dim_no (1 = Kostnadsställe, 6 = Projekt; both always exist): with the registered values (#OBJEKT) nested under each dimension. Dimensions are ordered by sort_order, values by code. Line-level tags on journal entries reference these values as {\"<sie_dim_no>\":\"<code>\"} in the `dimensions` map.",
    use_when="You need the valid dimension value codes before tagging journal-entry lines with a cost centre or project, or you are rendering a dimension picker.",
    do_not_use_for="Filtering reports (pass the dimension filter to the report endpoints once available) or reading which lines carry a tag (read the journal entries themselves).",
    pitfalls=(
      "Dimension value codes are STRINGS and case-sensitive: \"P001\", not 1.",
      "sie_dim_no is the key used in journal_entry_lines.dimensions, NOT the dimension row id.",
      "is_active=false values are historical (archived): do not tag new lines with them.",
      "resets_annually=true (dim 1) means balances reset each fiscal year; dim 6 (projekt) accumulates across years.",
    ),
    example={
      "response": {
        "data": {
          "dimensions": [
            {
              "id": "0e9c…",
              "is_active": True,
              "is_system": True,
              "name": "Kostnadsställe",
              "parent_sie_dim_no": None,
              "resets_annually": True,
              "sie_dim_no": 1,
              "sort_order": 10,
              "values": [{"code": "BUTIK", "end_date": None, "id": "a8f1…", "is_active": True, "name": "Butiken", "start_date": None}],
            }
          ]
        },
        "meta": _META,
      }
    },
  ),
  input=NoInput,
  output=DimensionsOutput,
  http=OperationHttpBinding(method="GET", path="/api/v1/companies/:companyId/dimensions"),
  run=_list,
)

DIMENSIONS_CREATE = Operation(
  id="dimensions.create",
  kind="write",
  scope="bookkeeping:write",
  risk="low",
  reversible=True,
  docs=OperationDocs(
    summary="Create a custom dimension (e.g. Avdelning, Kund, Fordon).",
    description="Adds a dimension to the registry (SIE #DIM). Omit sie_dim_no and the next free number from 20 is used: SIE reserves 1-19 for standardized meanings (1 Kostnadsställe, 6 Projekt, 7 Anställd, ...). parent_sie_dim_no declares an #UNDERDIM hierarchy and must name an existing dimension. Add values afterwards with POST /dimensions/{id}/values. Idempotent. Dry-runnable.",
    use_when="The company wants to follow up on something beyond kostnadsställe and projekt, and no existing dimension fits.",
    do_not_use_for="Adding a cost centre or project code: those are values of the system dimensions 1 and 6 (POST /dimensions/{id}/values).",
    pitfalls=(
      "An explicit sie_dim_no that is taken returns 409 DIMENSION_NUMBER_TAKEN; omit it to get the next free number.",
      "Numbers 1-19 have standardized SIE meanings: only use one when the dimension really is that (e.g. 7 Anställd).",
      "resets_annually defaults to true (balances reset each fiscal year, like kostnadsställe); set false for things that accumulate, like projekt.",
    ),
    example={"request": {"name": "Avdelning"}, "response": {"data": {"dimension": _DIMENSION_EXAMPLE}, "meta": _META}},
  ),
  input=CreateDimensionInput,
  output=CreatedDimensionOutput,
  error_codes=(
    "DIMENSION_NUMBER_TAKEN",
    "DIMENSION_PARENT_INVALID",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/dimensions"),
  mcp=OperationMcpBinding(
    name="gnubok_create_dimension",
    title="Create Dimension",
    description="Stage a new custom dimension (SIE #DIM) beside kostnadsställe (1) and projekt (6), e.g. Avdelning. Omit sie_dim_no for the next free number from 20. Add values with gnubok_create_dimension_value after approval.",
    keywords=(
      "ny dimension",
      "skapa dimension",
      "avdelning",
      "underdimension",
      "resultatenhet",
    ),
    stage=OperationStage(pending_type="create_dimension", title=_create_title),
  ),
  run=_create,
)

DIMENSIONS_UPDATE = Operation(
  id="dimensions.update",
  kind="write",
  scope="bookkeeping:write",
  risk="low",
  reversible=True,
  docs=OperationDocs(
    summary="Rename, archive or reorder a dimension.",
    description="Sparse update of a dimension: name, is_active (false archives it, hiding it from pickers while history keeps its tags) and sort_order. The system dimensions 1 (Kostnadsställe) and 6 (Projekt) can be archived and reordered but not renamed. sie_dim_no is immutable. Idempotent. Dry-runnable.",
    use_when="A dimension needs a clearer name, should stop being offered for new tags, or should move in the pickers.",
    do_not_use_for="Changing a value (use PATCH /dimensions/{id}/values/{valueId}) or removing a dimension (DELETE).",
    pitfalls=(
      "Renaming a system dimension returns 400 DIMENSION_SYSTEM_RENAME.",
      "At least one of name, is_active, sort_order must be sent.",
    ),
    example={
      "request": {"is_active": False},
      "response": {
        "data": {
          "id": "3c1d…",
          "is_active": False,
          "is_system": False,
          "name": "Avdelning",
          "parent_sie_dim_no": None,
          "resets_annually": True,
          "sie_dim_no": 20,
          "sort_order": 100,
        },
        "meta": _META,
      },
    },
  ),
  input=UpdateDimensionInput,
  output=DimensionOutput,
  error_codes=(
    "DIMENSION_NOT_FOUND",
    "DIMENSION_SYSTEM_RENAME",
  ),
  http=OperationHttpBinding(method="PATCH", path="/api/v1/companies/:companyId/dimensions/:id", path_params={"id": "dimension_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_update_dimension",
    title="Update Dimension",
    description="Stage a rename, archive (is_active=false) or reorder of a dimension. System dimensions 1 and 6 cannot be renamed.",
    keywords=(
      "byt namn dimension",
      "arkivera dimension",
      "dölj dimension",
    ),
    stage=OperationStage(pending_type="update_dimension", title=fixed_title("Ändra dimension")),
  ),
  run=_update,
)

DIMENSIONS_DELETE = Operation(
  id="dimensions.delete",
  kind="write",
  scope="bookkeeping:write",
  risk="medium",
  reversible=False,
  docs=OperationDocs(
    summary="Delete a custom dimension nobody has booked on.",
    description="Removes a custom dimension and its values. Refused for the system dimensions and for any dimension whose number is tagged on a posted or reversed verifikat line (BFL 7 kap: booked history is never pulled out from under a verifikat). Archive it with PATCH is_active=false instead. Idempotent. Dry-runnable.",
    use_when="A dimension was created by mistake and nothing has been booked on it.",
    do_not_use_for="Retiring a dimension that has been used: archive it (PATCH is_active=false).",
    pitfalls=(
      "A dimension used on any posted line returns 409 DIMENSION_REFERENCED naming it.",
      "System dimensions return 400 DIMENSION_SYSTEM_DELETE.",
    ),
    example={"response": {"data": {"deleted": True, "dimension_id": "3c1d…"}, "meta": _META}},
  ),
  input=DimensionInput,
  output=DeletedDimensionOutput,
  error_codes=(
    "DIMENSION_NOT_FOUND",
    "DIMENSION_SYSTEM_DELETE",
    "DIMENSION_REFERENCED",
  ),
  http=OperationHttpBinding(method="DELETE", path="/api/v1/companies/:companyId/dimensions/:id", path_params={"id": "dimension_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_delete_dimension",
    title="Delete Dimension",
    description="Stage deleting a custom dimension that nothing is booked on. Refused for dims 1 and 6 and for any dimension tagged on a posted line: archive it with gnubok_update_dimension instead.",
    keywords=(
      "ta bort dimension",
      "radera dimension",
    ),
    stage=OperationStage(pending_type="delete_dimension", title=fixed_title("Ta bort dimension")),
  ),
  run=_delete,
)

DIMENSION_OPERATIONS: tuple[Operation, ...] = (DIMENSIONS_LIST, DIMENSIONS_CREATE, DIMENSIONS_UPDATE, DIMENSIONS_DELETE)
