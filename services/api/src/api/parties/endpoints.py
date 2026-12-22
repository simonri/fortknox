"""Party routes (ports of src/app/api/parties/**, parties.api.01):

  POST /parties/decide          bulk confirm or dismiss suggested parties
  POST /parties/decide/undo     reverse the latest confirm or dismiss per party (30 days)
  POST /parties/merge           soft-merge parties into a survivor; returns the decision id for undo
  POST /parties/merge/undo      restore the parties one merge decision folded, within 30 days
  POST /parties/promote         confirm suggestions into supplier and/or customer rows
  POST /parties/promote/undo    reverse the latest promotion per party (30 days)
  POST /parties/aliases         a person corrects what the bank strings mean

The decision RPCs are ported in api.parties.rpc. A failed RPC is thrown as `<rpc> failed: <message>`, as the TS did,
and the wrapper answers the canonical envelope.
"""

from datetime import UTC, datetime
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.common.api_schemas.tail import (
  PartyAliasActionSchema,
  PartyDecideSchema,
  PartyMergeSchema,
  PartyPromoteSchema,
  PartyUndoDecisionsSchema,
  PartyUndoMergeSchema,
)
from api.common.errors import error_response_from_code
from api.common.observability.redact import iso_string
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import js_trim, zod_output
from api.parties import rpc
from api.parties.router import router
from api.parties.rows import attempt


@router.post("/parties/decide", summary="Confirm or dismiss suggested parties", response_model=None)
@with_route_context("parties.decide", require_write=True)
async def decide(request: Request, ctx: RouteContext) -> Response:
  try:
    body = zod_output(await validate_body(request, PartyDecideSchema, log=ctx.log, operation="parties.decide"))
  except ValidationFailed as failed:
    return failed.response
  try:
    count = await rpc.decide_parties(ctx.session, ctx.company_id, ctx.user.id, body["partyIds"], body["kind"], body.get("note"))
  except rpc.RpcError as e:
    raise RuntimeError(f"decide_parties failed: {e.message}") from e
  return JSONResponse({"data": {"count": count or 0, "kind": body["kind"]}})


@router.post("/parties/decide/undo", summary="Undo the latest confirm or dismiss", response_model=None)
@with_route_context("parties.decide.undo", require_write=True)
async def decide_undo(request: Request, ctx: RouteContext) -> Response:
  try:
    body = zod_output(await validate_body(request, PartyUndoDecisionsSchema, log=ctx.log, operation="parties.decide.undo"))
  except ValidationFailed as failed:
    return failed.response
  try:
    count = await rpc.undo_party_decisions(ctx.session, ctx.company_id, ctx.user.id, body["partyIds"])
  except rpc.RpcError as e:
    raise RuntimeError(f"undo_party_decisions failed: {e.message}") from e
  return JSONResponse({"data": {"count": count or 0}})


@router.post("/parties/merge", summary="Merge parties into a survivor", response_model=None)
@with_route_context("parties.merge", require_write=True)
async def merge(request: Request, ctx: RouteContext) -> Response:
  try:
    body = zod_output(await validate_body(request, PartyMergeSchema, log=ctx.log, operation="parties.merge"))
  except ValidationFailed as failed:
    return failed.response
  survivor_id, merged_ids = body["survivorId"], body["mergedIds"]
  if survivor_id in merged_ids:
    return error_response_from_code("VALIDATION_ERROR", ctx.log, request_id=ctx.request_id, details={"field": "mergedIds", "reason": "survivor_in_merged"})
  try:
    decision_id = await rpc.merge_parties(ctx.session, ctx.company_id, ctx.user.id, survivor_id, merged_ids, body.get("note"))
  except rpc.RpcError as e:
    if e.code == "23503":
      return error_response_from_code("NOT_FOUND", ctx.log, request_id=ctx.request_id)
    raise RuntimeError(f"merge_parties failed: {e.message}") from e
  return JSONResponse({"data": {"decisionId": decision_id, "survivorId": survivor_id, "mergedIds": merged_ids}})


@router.post("/parties/merge/undo", summary="Undo a merge", response_model=None)
@with_route_context("parties.merge.undo", require_write=True)
async def merge_undo(request: Request, ctx: RouteContext) -> Response:
  try:
    body = zod_output(await validate_body(request, PartyUndoMergeSchema, log=ctx.log, operation="parties.merge.undo"))
  except ValidationFailed as failed:
    return failed.response
  try:
    restored = await rpc.undo_party_merge(ctx.session, ctx.company_id, ctx.user.id, body["decisionId"])
  except rpc.RpcError as e:
    if e.code == "23503":
      return error_response_from_code("NOT_FOUND", ctx.log, request_id=ctx.request_id)
    raise RuntimeError(f"undo_party_merge failed: {e.message}") from e
  return JSONResponse({"data": {"restored": restored or 0}})


@router.post("/parties/promote", summary="Promote suggestions into supplier or customer rows", response_model=None)
@with_route_context("parties.promote", require_write=True)
async def promote(request: Request, ctx: RouteContext) -> Response:
  """Each item becomes a supplier and/or customer row filled from the party's facts; undo through
  /parties/promote/undo for 30 days."""
  try:
    body = zod_output(await validate_body(request, PartyPromoteSchema, log=ctx.log, operation="parties.promote"))
  except ValidationFailed as failed:
    return failed.response
  items = [{"party_id": i["partyId"], "roles": i["roles"]} for i in body["items"]]
  try:
    r = await rpc.promote_parties(ctx.session, ctx.company_id, ctx.user.id, items)
  except rpc.RpcError as e:
    if e.code == "23503":
      return error_response_from_code("NOT_FOUND", ctx.log, request_id=ctx.request_id)
    raise RuntimeError(f"promote_parties failed: {e.message}") from e
  return JSONResponse({"data": {"parties": r.get("parties", 0), "suppliers": r.get("suppliers", 0), "customers": r.get("customers", 0)}})


@router.post("/parties/promote/undo", summary="Undo the latest promotion", response_model=None)
@with_route_context("parties.promote.undo", require_write=True)
async def promote_undo(request: Request, ctx: RouteContext) -> Response:
  try:
    body = zod_output(await validate_body(request, PartyUndoDecisionsSchema, log=ctx.log, operation="parties.promote.undo"))
  except ValidationFailed as failed:
    return failed.response
  try:
    count = await rpc.undo_party_promotions(ctx.session, ctx.company_id, ctx.user.id, body["partyIds"])
  except rpc.RpcError as e:
    raise RuntimeError(f"undo_party_promotions failed: {e.message}") from e
  return JSONResponse({"data": {"count": count or 0}})


_NAMELESS_KINDS = frozenset({"payroll", "transfer", "category", "unsure"})


@router.post("/parties/aliases", summary="Correct what bank strings mean", response_model=None)
@with_route_context("parties.aliases", require_write=True)
async def aliases(request: Request, ctx: RouteContext) -> Response:
  """The live rows for the keys are superseded and stamped with the outcome (agree when the person kept the name,
  disagree otherwise), and one new row per key records the person's answer with confidence 1. A rename links to the
  party that already carries the name, when there is one. The resolver never rewrites a person's row: it only reads
  strings without a live alias. A viewer is refused: the write policies on counterparty_aliases checked membership only."""
  log = ctx.log
  try:
    body = zod_output(await validate_body(request, PartyAliasActionSchema, log=log, operation="parties.aliases"))
  except ValidationFailed as failed:
    return failed.response
  alias_keys, action = body["aliasKeys"], body["action"]
  name = js_trim(body["name"]) if body.get("name") is not None else None

  live_result = await attempt(
    ctx.session,
    """
      SELECT id, alias_key, sample_text, display_name, kind, rail, country, what FROM counterparty_aliases
      WHERE company_id = :c AND superseded_at IS NULL AND alias_key = ANY(CAST(:keys AS text[]))
    """,
    {"c": ctx.company_id, "keys": alias_keys},
  )
  if live_result.error is not None:
    log.warning("alias read failed", message=str(live_result.error))
    return error_response_from_code("INTERNAL_ERROR", log, request_id=ctx.request_id)
  live = live_result.rows
  if not live:
    return error_response_from_code("NOT_FOUND", log, request_id=ctx.request_id)

  party_id: str | None = None
  if action == "rename" and name:
    party = await attempt(
      ctx.session,
      """
        SELECT id FROM parties
        WHERE company_id = :c AND archived_at IS NULL AND merged_into IS NULL AND display_name ILIKE :name
        LIMIT 1
      """,
      {"c": ctx.company_id, "name": name},
    )
    party_id = str(party.rows[0]["id"]) if party.error is None and party.rows else None

  now = iso_string(datetime.now(UTC))
  for row in live:
    agree = action == "rename" and bool(row["display_name"]) and bool(name) and js_trim(row["display_name"]).lower() == name.lower()  # type: ignore[union-attr]
    stamped = await attempt(
      ctx.session,
      """
        UPDATE counterparty_aliases
        SET superseded_at = CAST(CAST(:now AS text) AS timestamptz), human_outcome = :outcome, outcome_at = CAST(CAST(:now AS text) AS timestamptz)
        WHERE id = :id AND company_id = :c
      """,
      {"now": now, "outcome": "agree" if agree else "disagree", "id": row["id"], "c": ctx.company_id},
    )
    if stamped.error is not None:
      log.warning("alias supersede failed", message=str(stamped.error), id=str(row["id"]))
      return error_response_from_code("INTERNAL_ERROR", log, request_id=ctx.request_id)

  def answer(row: dict[str, Any]) -> dict[str, Any]:
    rename = action == "rename"
    return {
      "c": ctx.company_id,
      "u": ctx.user.id,
      "alias_key": row["alias_key"],
      "sample_text": row["sample_text"],
      "party_id": party_id if rename else None,
      "display_name": name if rename else None,
      "kind": ("merchant" if row["kind"] in _NAMELESS_KINDS else row["kind"]) if rename else "unsure",
      "rail": row["rail"],
      "country": row["country"],
      "what": row["what"] if rename else None,
      "band": "link" if rename else "nil",
    }

  inserted = await attempt(
    ctx.session,
    """
      INSERT INTO counterparty_aliases (company_id, user_id, alias_key, sample_text, party_id, display_name, kind, rail, country, what,
                                        source, confidence, band, verified)
      VALUES (:c, :u, :alias_key, :sample_text, CAST(:party_id AS uuid), :display_name, :kind, :rail, :country, :what, 'person', 1, :band, true)
    """,
    [answer(row) for row in live],
  )
  if inserted.error is not None:
    log.warning("alias insert failed", message=str(inserted.error))
    return error_response_from_code("INTERNAL_ERROR", log, request_id=ctx.request_id)

  return JSONResponse({"data": {"updated": len(live), "partyId": party_id}})


# The register, list, registry, suggest, resolver and enrich routes register on the same router.
from api.parties import register_endpoints, setoff_endpoints  # noqa: F401

__all__ = ["router"]
