# ruff: noqa: E501 (the reads keep their statements on single lines)
"""The party register, list, registry and enrichment routes (ports of src/app/api/parties/**, parties.api.01):

  GET  /parties                             the Kontakter register (counts for every view, rows of the requested one)
  GET  /parties/list                        Motparter: parties and resolver readings as one flat list
  GET  /parties/registry?org_number=        what SCB knows about a Swedish legal person, for the create forms
  POST /parties/suggest                     run the suggestion pipeline for the active company
  POST /parties/resolver/run                name the new bank strings now, instead of waiting for the nightly cron
  GET  /parties/{id}                        the dossier for one party
  POST /parties/{id}/enrich                 fetch the party's registry facts from SCB and record them with provenance
  GET  /parties/{id}/enrich/candidates?q=   SCB companies whose name matches, for the picker

The static paths are registered before /parties/{id}, which FastAPI would otherwise match first. The resolver cron is
the parties.resolver actor (api.parties.jobs).
"""

import re
from datetime import UTC, datetime
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.common.api_schemas.tail import (
  PartiesListQuerySchema,
  PartiesRegisterQuerySchema,
  PartyEnrichSchema,
  PartyRegistryLookupQuerySchema,
  PartySearchRegistryQuerySchema,
)
from api.common.errors import error_response_from_code
from api.common.js_json import json_parse
from api.common.observability.redact import iso_string
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_query
from api.common.zod import ZodValidationError, js_trim, parse, zod_output
from api.companies import capabilities
from api.companies.entitlement_keys import CAPABILITY
from api.parties import ai_name, rpc
from api.parties import list as counterpart_list
from api.parties import register as register_model
from api.parties import suggest as suggest_pipeline
from api.parties.registry_form_fill import registry_lookup_key
from api.parties.registry_name import display_name_from_registry, same_name
from api.parties.registry_search import needs_model_reading, plan_registry_queries
from api.parties.registry_summary import contact_fill, registry_summary
from api.parties.resolver import run as resolver
from api.parties.router import router
from api.parties.rows import attempt
from api.parties.scb import client as scb_client
from api.parties.scb import config as scb_config
from api.parties.scb.org_number import is_legal_person_org_number
from api.parties.scb.transport import ScbApiError

_PARTY_ID = re.compile(r"[0-9a-fA-F-]{36}")


@router.get("/parties", summary="The Kontakter register", response_model=None)
@with_route_context("parties.list")
async def get_register(request: Request, ctx: RouteContext) -> Response:
  """One response carries the counts for every view plus the rows of the requested view, so the segmented switch
  never waits on a second request."""
  try:
    q = zod_output(validate_query(request.query_params, PartiesRegisterQuerySchema, log=ctx.log, operation="parties.list"))
  except ValidationFailed as failed:
    return failed.response
  register = await register_model.get_register(ctx.session, ctx.company_id, view=q.get("view"), q=q.get("q"), period=q.get("period"))
  return JSONResponse({"data": register})


@router.get("/parties/list", summary="Motparter as one flat list", response_model=None)
@with_route_context("parties.counterparts")
async def get_counterparts(request: Request, ctx: RouteContext) -> Response:
  """Parties and resolver readings alike, with money from the bank side when there is one and from the ledger
  otherwise."""
  try:
    q = zod_output(validate_query(request.query_params, PartiesListQuerySchema, log=ctx.log, operation="parties.counterparts"))
  except ValidationFailed as failed:
    return failed.response
  data = await counterpart_list.get_counterpart_list(ctx.session, ctx.company_id, q=q.get("q"), period=q.get("period"))
  return JSONResponse({"data": data})


@router.get("/parties/registry", summary="Look up a Swedish legal person in SCB's register", response_model=None)
@with_route_context("parties.registry.lookup", require_write=True)
async def registry_lookup(request: Request, ctx: RouteContext) -> Response:
  """Reads only: no party, no facts, no row is written. An environment without SCB credentials answers 503 before
  anything else, and a personnummer (a sole trader's org number) never reaches SCB. Writers only: the lookup exists
  to create a row, which viewers cannot."""
  if not scb_config.is_scb_configured():
    return error_response_from_code("SCB_NOT_CONFIGURED", ctx.log, request_id=ctx.request_id)
  try:
    q = zod_output(validate_query(request.query_params, PartyRegistryLookupQuerySchema, log=ctx.log, operation="parties.registry.lookup"))
  except ValidationFailed as failed:
    return failed.response

  org_number = registry_lookup_key(q["org_number"])
  if not org_number:
    return error_response_from_code("SCB_NOT_A_LEGAL_PERSON", ctx.log, request_id=ctx.request_id)

  try:
    lookup = await scb_client.create_scb_client(scb_config.scb_config_from_env(), session=ctx.session).lookup_by_org_number(org_number)
  except Exception as err:
    ctx.log.warning("scb lookup failed", orgNumber=org_number, status=err.status if isinstance(err, ScbApiError) else None, message=str(err))
    return error_response_from_code("SCB_LOOKUP_FAILED", ctx.log, request_id=ctx.request_id)

  registry = registry_summary([{**f.to_dict(), "source": "registry_scb", "fetchedAt": lookup.fetched_at} for f in lookup.facts]) if lookup.found else None
  if registry is None:
    return JSONResponse({"data": {"found": False, "orgNumber": org_number}})
  name = display_name_from_registry(registry["legal_name"]) if registry["legal_name"] else ""
  return JSONResponse({"data": {"found": True, "orgNumber": org_number, "name": name, "registry": registry}})


@router.post("/parties/suggest", summary="Refresh the party suggestions", response_model=None)
@with_route_context("parties.suggest", require_write=True)
async def suggest(ctx: RouteContext) -> Response:
  """Idempotent: re-running attaches new evidence and creates nothing a person already decided on."""
  summary = await suggest_pipeline.suggest_parties_for_company(ctx.session, ctx.company_id, ctx.user.id)
  ctx.log.info("party suggestions refreshed", **summary)
  return JSONResponse({"data": summary})


@router.post("/parties/resolver/run", summary="Name the new bank strings now", response_model=None)
@with_route_context("parties.resolver_run", require_write=True)
async def resolver_run(ctx: RouteContext) -> Response:
  """A write (alias rows), so a viewer cannot trigger it; the nightly cron is the background path, this route is the
  person pressing Läs nya."""
  if resolver.resolver_mode() == "off":
    return JSONResponse({"data": {"skipped": True, "planned": 0, "written": 0}})
  try:
    summary = await resolver.resolve_company_counterparts(ctx.session, ctx.company_id, max_model_lines=200)
  except Exception as err:
    ctx.log.warning("counterpart resolver run failed", message=str(err))
    return error_response_from_code("INTERNAL_ERROR", ctx.log, request_id=ctx.request_id)
  s = summary.to_dict()
  return JSONResponse(
    {
      "data": {
        "skipped": False,
        "strings": s["strings"],
        "planned": s["planned"],
        "written": s["written"],
        "modelLines": s["modelLines"],
        "byBand": s["byBand"],
      }
    }
  )


@router.get("/parties/{party_id}", summary="The dossier for one party", response_model=None)
@with_route_context("parties.get")
async def get_dossier(request: Request, ctx: RouteContext, party_id: str) -> Response:
  """Facts, identities, decisions, vouchers. ?period=12m reads its ledger stats for the last 12 months, as the Parter
  list it opens from; anything else is the whole history."""
  if not _PARTY_ID.fullmatch(party_id):
    return error_response_from_code("NOT_FOUND", ctx.log, request_id=ctx.request_id)
  period: register_model.RegisterPeriod = "12m" if request.query_params.get("period") == "12m" else "all"
  dossier = await register_model.get_dossier(ctx.session, ctx.company_id, party_id, period=period)
  if dossier is None:
    return error_response_from_code("NOT_FOUND", ctx.log, request_id=ctx.request_id)
  return JSONResponse({"data": dossier, "scbConfigured": scb_config.is_scb_configured()})


def _flatten(e: ZodValidationError) -> dict[str, Any]:
  """ZodError.flatten(): form errors (no path) and field errors keyed by the first path segment."""
  form: list[str] = []
  fields: dict[str, list[str]] = {}
  for issue in e.issues:
    if issue.path:
      fields.setdefault(str(issue.path[0]), []).append(issue.message)
    else:
      form.append(issue.message)
  return {"formErrors": form, "fieldErrors": fields}


async def _record_facts(ctx: RouteContext, party_id: str, source: str, facts: list[dict[str, Any]], fetched_at: str) -> dict[str, int]:
  try:
    return await rpc.record_party_facts(ctx.session, ctx.company_id, ctx.user.id, party_id, source, facts, fetched_at)
  except rpc.RpcError as e:
    raise RuntimeError(f"record_party_facts failed: {e.message}") from e


@router.post("/parties/{party_id}/enrich", summary="Fetch a party's registry facts from SCB", response_model=None)
@with_route_context("parties.enrich", require_write=True)
async def enrich(request: Request, ctx: RouteContext, party_id: str) -> Response:
  """Legal persons only: a sole trader's org number is a personnummer and stays out of registry lookups. Body
  {orgNumber} is the picker's answer for a party that had none: the choice is recorded as a fact with source 'user'
  and set on the party before the fetch. A number already held by another live party is refused (merge them
  instead)."""
  log = ctx.log
  if not _PARTY_ID.fullmatch(party_id):
    return error_response_from_code("NOT_FOUND", log, request_id=ctx.request_id)
  if not scb_config.is_scb_configured():
    return error_response_from_code("SCB_NOT_CONFIGURED", log, request_id=ctx.request_id)
  # A body is optional (the plain button sends none); when present it is the picker's answer.
  chosen: str | None = None
  raw = js_trim((await request.body()).decode("utf-8", errors="replace"))
  if raw:
    try:
      parsed = json_parse(raw)
    except (ValueError, RecursionError):
      return error_response_from_code("VALIDATION_ERROR", log, request_id=ctx.request_id, details={"reason": "invalid_json"})
    try:
      chosen = zod_output(parse(PartyEnrichSchema, parsed)).get("orgNumber")
    except ZodValidationError as e:
      return error_response_from_code("VALIDATION_ERROR", log, request_id=ctx.request_id, details=_flatten(e))

  c = {"c": ctx.company_id, "p": party_id}
  found = await attempt(
    ctx.session,
    "SELECT id::text AS id, display_name, org_number, legal_name, vat_number FROM parties WHERE company_id = :c AND id = CAST(CAST(:p AS text) AS uuid) AND merged_into IS NULL",
    c,
  )
  if found.error is not None:
    raise RuntimeError(f"parties lookup failed: {found.error}")
  if not found.rows:
    return error_response_from_code("NOT_FOUND", log, request_id=ctx.request_id)
  p = dict(found.rows[0])

  if chosen and chosen != p["org_number"]:
    if not is_legal_person_org_number(chosen):
      return error_response_from_code("SCB_NOT_A_LEGAL_PERSON", log, request_id=ctx.request_id)
    if p["org_number"]:
      return error_response_from_code("CONFLICT", log, request_id=ctx.request_id, details={"reason": "party_has_org_number", "orgNumber": p["org_number"]})
    holder = await attempt(
      ctx.session,
      "SELECT id::text AS id, display_name FROM parties WHERE company_id = :c AND org_number = :o AND merged_into IS NULL LIMIT 1",
      {"c": ctx.company_id, "o": chosen},
    )
    if holder.error is None and holder.rows:
      h = holder.rows[0]
      return error_response_from_code(
        "CONFLICT", log, request_id=ctx.request_id, details={"reason": "org_number_taken", "partyId": h["id"], "displayName": h["display_name"]}
      )
    set_number = await attempt(
      ctx.session, "UPDATE parties SET org_number = :o WHERE company_id = :c AND id = CAST(CAST(:p AS text) AS uuid)", {**c, "o": chosen}
    )
    if set_number.error is not None:
      raise RuntimeError(f"parties update failed: {set_number.error}")
    await _record_facts(
      ctx, party_id, "user", [{"field": "org_number", "value": chosen, "reference": {"picked_from": "scb_search"}}], iso_string(datetime.now(UTC))
    )
    p["org_number"] = chosen

  if not is_legal_person_org_number(p["org_number"]):
    return error_response_from_code("SCB_NOT_A_LEGAL_PERSON", log, request_id=ctx.request_id)

  try:
    lookup = await scb_client.create_scb_client(scb_config.scb_config_from_env(), session=ctx.session).lookup_by_org_number(p["org_number"])
  except Exception as err:
    log.warning("scb lookup failed", partyId=party_id, status=err.status if isinstance(err, ScbApiError) else None, message=str(err))
    return error_response_from_code("SCB_LOOKUP_FAILED", log, request_id=ctx.request_id)

  if not lookup.found:
    return JSONResponse({"data": {"found": False, "orgNumber": p["org_number"], "inserted": 0, "superseded": 0, "refreshed": 0}})

  # What the register said last time, read before the new facts land: a contact field that still carries it was never
  # touched by a person and may follow the register.
  previous = await attempt(
    ctx.session,
    "SELECT field, value, source FROM party_facts WHERE company_id = :c AND party_id = CAST(CAST(:p AS text) AS uuid) AND source = 'registry_scb' AND field IN ('email', 'phone', 'postal_address') AND superseded_at IS NULL",
    c,
  )
  previous_summary = registry_summary([dict(r) for r in previous.rows] if previous.error is None else [])
  before = previous_summary["contact"] if previous_summary else None

  facts = [f.to_dict() for f in lookup.facts]
  summary = await _record_facts(
    ctx,
    party_id,
    "registry_scb",
    [{**f, "reference": {**(f.get("reference") or {}), "layout": "Je", "pe_org_nr": lookup.pe_org_nr}} for f in facts],
    lookup.fetched_at,
  )

  # Survivorship: user > registry > document. The registry's legal name replaces one read from documents or none at
  # all, but never one a person entered (a legal_name fact with source 'user').
  legal = next((f.value for f in lookup.facts if f.field == "legal_name"), None)
  renamed_to: str | None = None
  if isinstance(legal, str) and legal:
    users = await attempt(
      ctx.session,
      "SELECT count(*) AS n FROM party_facts WHERE company_id = :c AND party_id = CAST(CAST(:p AS text) AS uuid) AND field = 'legal_name' AND source = 'user' AND superseded_at IS NULL",
      c,
    )
    count = users.rows[0]["n"] if users.error is None and users.rows else None
    if not count:
      # The register's name also becomes the name people see, on the party and on the supplier and customer rows
      # that still carry the party's old name. A name a person set on the row (different from the party's) stays.
      display = display_name_from_registry(legal)
      update: dict[str, str] = {}
      if legal != p["legal_name"]:
        update["legal_name"] = legal
      if not same_name(p["display_name"], display):
        update["display_name"] = display
        renamed_to = display
      if update:
        assignments = ", ".join(f"{k} = :v_{k}" for k in update)
        renamed = await attempt(
          ctx.session,
          f"UPDATE parties SET {assignments} WHERE company_id = :c AND id = CAST(CAST(:p AS text) AS uuid)",
          {**c, **{f"v_{k}": v for k, v in update.items()}},
        )
        # A party the aktiebok names is renamed by the owner or an admin only (parties_share_register_guard): when the
        # party keeps its name, so do its supplier and customer rows.
        if renamed.error is not None:
          renamed_to = None
      if renamed_to:
        for table in ("suppliers", "customers"):
          await attempt(
            ctx.session,
            f"UPDATE {table} SET name = :n WHERE company_id = :c AND party_id = CAST(CAST(:p AS text) AS uuid) AND name = :old",
            {**c, "n": renamed_to, "old": p["display_name"]},
          )

  # The VAT number has one valid form, so it fills an empty field outright, on the party and on the rows that point at it.
  vat = next((f.value for f in lookup.facts if f.field == "vat_number"), None)
  if isinstance(vat, str) and vat:
    if not p["vat_number"]:
      await attempt(ctx.session, "UPDATE parties SET vat_number = :v WHERE company_id = :c AND id = CAST(CAST(:p AS text) AS uuid)", {**c, "v": vat})
    for table in ("suppliers", "customers"):
      await attempt(
        ctx.session,
        f"UPDATE {table} SET vat_number = :v WHERE company_id = :c AND party_id = CAST(CAST(:p AS text) AS uuid) AND vat_number IS NULL",
        {**c, "v": vat},
      )

  # The register's contact details land on the supplier and customer rows that point at the party: an empty field, or
  # one still carrying what the register said last time, takes the new value. A value a person typed stays.
  now_summary = registry_summary([{**f, "source": "registry_scb"} for f in facts])
  now = now_summary["contact"] if now_summary else None
  filled: dict[str, list[str]] = {}
  if now and (now["email"] or now["phone"] or now["address"]):
    for table in ("suppliers", "customers"):
      rows = await attempt(
        ctx.session,
        f"SELECT id::text AS id, email, phone, address_line1, address_line2, postal_code, city FROM {table} WHERE company_id = :c AND party_id = CAST(CAST(:p AS text) AS uuid)",
        c,
      )
      for row in rows.rows if rows.error is None else []:
        fill = contact_fill(dict(row), now, before)
        if not fill:
          continue
        assignments = ", ".join(f"{k} = :v_{k}" for k in fill)
        written = await attempt(
          ctx.session,
          f"UPDATE {table} SET {assignments} WHERE company_id = :c AND id = CAST(CAST(:id AS text) AS uuid)",
          {"c": ctx.company_id, "id": row["id"], **{f"v_{k}": v for k, v in fill.items()}},
        )
        if written.error is not None:
          log.warning("contact fill failed", table=table, rowId=row["id"], message=str(written.error))
        else:
          filled[table] = [*filled.get(table, []), *fill]

  return JSONResponse(
    {
      "data": {
        "found": True,
        "orgNumber": p["org_number"],
        "inserted": summary.get("inserted") or 0,
        "superseded": summary.get("superseded") or 0,
        "refreshed": summary.get("refreshed") or 0,
        "facts": facts,
        "renamedTo": renamed_to,
        "filled": filled,
      }
    }
  )


@router.get("/parties/{party_id}/enrich/candidates", summary="SCB companies whose name matches the party", response_model=None)
@with_route_context("parties.enrich.candidates")
async def enrich_candidates(request: Request, ctx: RouteContext, party_id: str) -> Response:
  """Without q the server plans the search itself from the party's name and voucher texts: the Swedish legal person
  named in the text first, the cleaned head last, and no SCB call at all when the text names a foreign company.
  Never chooses; the user does, and the choice lands through POST .../enrich."""
  log = ctx.log
  if not _PARTY_ID.fullmatch(party_id):
    return error_response_from_code("NOT_FOUND", log, request_id=ctx.request_id)
  try:
    q = zod_output(validate_query(request.query_params, PartySearchRegistryQuerySchema, log=log, operation="parties.enrich.candidates"))
  except ValidationFailed as failed:
    return failed.response
  if not scb_config.is_scb_configured():
    return error_response_from_code("SCB_NOT_CONFIGURED", log, request_id=ctx.request_id)

  c = {"c": ctx.company_id, "p": party_id}
  found = await attempt(
    ctx.session,
    "SELECT id::text AS id, display_name, legal_name FROM parties WHERE company_id = :c AND id = CAST(CAST(:p AS text) AS uuid) AND merged_into IS NULL",
    c,
  )
  if found.error is not None:
    raise RuntimeError(f"parties lookup failed: {found.error}")
  if not found.rows:
    return error_response_from_code("NOT_FOUND", log, request_id=ctx.request_id)
  p = dict(found.rows[0])

  explicit = js_trim(q["q"]) if q.get("q") is not None else None
  foreign: dict[str, Any] | None = None
  ai_read: dict[str, Any] | None = None
  if explicit:
    queries = [explicit]
  else:
    facts = await attempt(
      ctx.session,
      "SELECT field, value FROM party_facts WHERE company_id = :c AND party_id = CAST(CAST(:p AS text) AS uuid) AND field IN ('voucher_text', 'ai_name') AND superseded_at IS NULL",
      c,
    )
    if facts.error is not None:
      raise RuntimeError(f"party_facts lookup failed: {facts.error}")
    rows = [dict(r) for r in facts.rows]
    voucher_texts = [v for f in rows if f["field"] == "voucher_text" and isinstance(f["value"], list) for v in f["value"] if isinstance(v, str)]
    plan = plan_registry_queries(legal_name=p["legal_name"], display_name=p["display_name"], voucher_texts=voucher_texts)

    # A bank memo the rules could not anchor: the model reads it once, the reading is kept as a fact with source
    # 'model', and the search runs on the reading. Same gate as every other model call on the company's data: the AI
    # capability.
    if needs_model_reading(plan) and ai_name.ai_name_available() and await capabilities.has_capability(ctx.session, ctx.company_id, CAPABILITY.ai):
      cached = next((f["value"] for f in rows if f["field"] == "ai_name"), None)
      reading: dict[str, Any] | None = (
        {
          "name": cached.get("name"),
          "country": cached.get("country"),
          "vatNumber": cached.get("vatNumber"),
          "confidence": cached.get("confidence") if cached.get("confidence") is not None else "low",
          "model": cached.get("model") if cached.get("model") is not None else "",
        }
        if isinstance(cached, dict) and "name" in cached
        else None
      )
      if reading is None:
        read = await ai_name.read_counterpart_name([p["display_name"], *voucher_texts])
        if read is not None:
          reading = read.to_dict()
          try:
            await rpc.record_party_facts(
              ctx.session,
              ctx.company_id,
              ctx.user.id,
              party_id,
              "model",
              [{"field": "ai_name", "value": reading, "reference": {"model": read.model, "texts": len(voucher_texts)}}],
              iso_string(datetime.now(UTC)),
            )
          except rpc.RpcError as e:
            log.warning("record_party_facts (model reading) failed", partyId=party_id, message=e.message)
      if reading and reading.get("name"):
        ai_read = {"name": reading["name"], "country": reading.get("country")}
        read_plan = plan_registry_queries(legal_name=reading["name"], display_name=p["display_name"], voucher_texts=[])
        if reading.get("country") and reading["country"] != "SE" and not any(cand.source == "legal_form" and not cand.foreign for cand in read_plan.candidates):
          plan = type(read_plan)(queries=[], foreign={"name": reading["name"], "country": reading["country"]}, candidates=read_plan.candidates)
        else:
          plan = read_plan
    queries = plan.queries
    foreign = plan.foreign

  if not queries:
    return JSONResponse(
      {
        "data": {
          "query": foreign["name"] if foreign else p["display_name"],
          "mode": "starts_with",
          "total": 0,
          "truncated": False,
          "candidates": [],
          "queries": [],
          "foreign": foreign,
          "aiRead": ai_read,
        }
      }
    )

  try:
    client = scb_client.create_scb_client(scb_config.scb_config_from_env(), session=ctx.session)
    last: scb_client.ScbSearchResult | None = None
    for query in queries:
      last = await client.search_by_name(query)
      if last.candidates or last.truncated:
        break
    assert last is not None
    return JSONResponse({"data": {**last.to_dict(), "queries": queries, "foreign": foreign, "aiRead": ai_read}})
  except Exception as err:
    log.warning("scb search failed", partyId=party_id, status=err.status if isinstance(err, ScbApiError) else None, message=str(err))
    return error_response_from_code("SCB_LOOKUP_FAILED", log, request_id=ctx.request_id)
