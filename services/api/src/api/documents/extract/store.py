"""Arkiv phase 3: the stored record of a document (port of src/lib/documents/extract/store.ts). A model run writes a
consensus row; a person settling fields writes a human row on top of it. Both go through save_document_extraction
(repository.save_document_extraction, the RPC's port), which supersedes the current row in one transaction and refuses
when it changed since it was read.

Each supabase call of the TS was its own statement; here each read runs through `repository.fetch` (a savepoint), so
a failed one ends this run as `{status: 'error'}` without aborting the caller's transaction.
"""

import hashlib
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.ai import get_ai_status
from api.arkiv import service as arkiv
from api.common.js_error import is_object_prototype_key, js_slice
from api.common.js_json import js_stringify, to_js_value
from api.common.zod import js_trim
from api.documents import repository
from api.documents.classify.classify import CompanyIdentity
from api.documents.extract.acting import acting_fields
from api.documents.extract.eager import eager_schema
from api.documents.extract.extract import EXTRACTOR_NAME, EXTRACTOR_VERSION, read_fields
from api.documents.extract.fields import Payload, js_strict_equal, normalize_value
from api.documents.extract.locate import PageText
from api.documents.extract.merge import CheckFailure, run_checks
from api.documents.extract.schemas import ExtractionSchemaDef, field_kinds, json_schema_for, schema_for_type
from api.documents.extraction_failure import classify_extraction_error
from api.documents.provenance import ActivityInput, human_agent, record_activity, software_agent
from api.documents.read.types import PROVIDER_UNAVAILABLE

type SkipReason = Literal["ai_unconfigured", "not_found", "not_admitted", "no_type", "no_text", "up_to_date", "no_extraction", "unknown_fields"]

# ExtractOutcome: `{status: 'extracted', extractionId, schemaType, reviewFields}`, `{status: 'skipped', reason}` or
# `{status: 'error', reason}`, as the TS returned it (the routes read these keys).
type ExtractOutcome = dict[str, Any]


async def extract_document(session: AsyncSession, document_id: str | UUID, company: CompanyIdentity) -> ExtractOutcome:
  document_id = str(document_id)
  if not get_ai_status().configured:
    return _skip("ai_unconfigured")
  try:
    doc = await _load_document(session, document_id)
    if doc is None:
      return _skip("not_found")
    if doc["admission_state"] != "admitted":
      return _skip("not_admitted")
    if not doc["doc_type"]:
      return _skip("no_type")
    definition = schema_for_type(doc["doc_type"])
    # On arrival only the eager fields are read; the rest of the vocabulary waits for a question (gnubok_ask_document).
    eager = eager_schema(definition)
    current = await _load_current_extraction(session, document_id)
    # For the same schema a person's record stands, and a model's record stands until the schema version moves.
    if (
      current is not None
      and current["schema_type"] == definition["schemaType"]
      and (current["pass"] == "human" or current["schema_version"] == definition["version"])
    ):
      return _skip("up_to_date")
    pages = await _load_pages(session, document_id)
    if not any(js_trim(p["text"]) for p in pages):
      return _skip("no_text")

    started_at = datetime.now(UTC)
    run = await read_fields(definition=eager, company=company, file_name=doc["file_name"], pages=pages)
    # Only what something acts on goes to a person; the rest keeps both readings in the record.
    acting = acting_fields(definition["schemaType"])
    run.review_fields = [name for name in run.review_fields if name in acting]
    level = await _autonomy_level(session, str(doc["company_id"]), definition["schemaType"])
    audit = audit_sample(document_id, eager, run.review_fields, arkiv.audit_one_in(level))
    if audit is not None:
      run.review_fields.append(audit)
      run.checks.append({"check": "audit", "field": audit})
    await _register_schema(session, eager)
    activity_id = await record_activity(
      session,
      ActivityInput(
        company_id=doc["company_id"],
        document_id=document_id,
        agent_id=await software_agent(session, EXTRACTOR_NAME, EXTRACTOR_VERSION),
        kind="extract",
        schema_type=definition["schemaType"],
        schema_version=definition["version"],
        model_ids=run.model_ids,
        prompt_sha256=run.prompt_sha256,
        started_at=started_at,
        outcome="review" if run.review_fields else "settled",
        detail={"pages_sent": run.pages_sent},
      ),
    )
    return await _save_extraction(
      session,
      document_id,
      schema_type=definition["schemaType"],
      schema_version=definition["version"],
      activity_id=activity_id,
      supersedes_id=current["id"] if current is not None else None,
      extraction_pass="consensus",
      payload=run.payload,
      checks=run.checks,
      review_fields=run.review_fields,
    )
  except Exception as e:
    return _failure(e)


async def record_human_fields(session: AsyncSession, document_id: str, user_id: UUID | str, values: dict[str, Any]) -> ExtractOutcome:
  """A person settles fields of the current record. The settled fields carry the person's value with full confidence
  and leave the review list, even when a check still objects (the failure stays in validation for anyone to see)."""
  try:
    doc = await _load_document(session, document_id)
    if doc is None:
      return _skip("not_found")
    current = await _load_current_extraction(session, document_id)
    if current is None:
      return _skip("no_extraction")
    definition = schema_for_type(current["schema_type"])
    kinds = field_kinds(definition)
    settled = list(values)
    # `name in kinds` on the TS object also takes Object.prototype's keys (constructor, toString, ...): such a name is
    # settled with an undefined kind, so its `normalized` is undefined and JSON drops it (PLAN 1 decision 1, the
    # quirk kept; FOLLOWUPS). `__proto__` never reaches here as a key in the TS (the body's record parse assigns it
    # as the prototype) and stays unknown.
    if any(name not in kinds and not _prototype_key(name) for name in settled):
      return _skip("unknown_fields")

    current_payload: Payload = current["payload"] or {}
    payload: Payload = {**current_payload}
    for name in settled:
      previous = current_payload.get(name)
      settled_field: dict[str, Any] = {"value": values[name]}
      if name in kinds:
        settled_field["normalized"] = normalize_value(kinds[name], values[name])
      settled_field |= {
        "page": previous.get("page") if previous is not None else None,
        "quote": previous.get("quote") if previous is not None else None,
        "bbox": previous.get("bbox") if previous is not None else None,
        "confidence": 1,
        "method": "human",
        "readings": _or_empty(previous.get("readings") if previous is not None else None),
      }
      payload[name] = settled_field  # type: ignore[assignment]
    checks = run_checks(definition, payload)
    acting = acting_fields(current["schema_type"])
    review_fields = [name for name in dict.fromkeys([*current["review_fields"], *(c["field"] for c in checks)]) if name not in settled and name in acting]
    # An audited field the person confirmed as read, or changed, is what the autonomy ladder counts.
    audited = next((c for c in current.get("validation") or [] if c.get("check") == "audit" and c.get("field") in settled), None)
    audit = None
    if audited is not None:
      f = audited["field"]
      previous_normalized = current_payload[f].get("normalized") if f in current_payload else None
      audit = {"field": f, "changed": not js_strict_equal(normalize_value(kinds[f], values[f]), previous_normalized)}
    activity_id = await record_activity(
      session,
      ActivityInput(
        company_id=doc["company_id"],
        document_id=document_id,
        agent_id=await human_agent(session, user_id),
        kind="review",
        schema_type=current["schema_type"],
        schema_version=current["schema_version"],
        outcome="review" if review_fields else "settled",
        detail={"fields": settled, "audit": audit} if audit is not None else {"fields": settled},
      ),
    )
    arkiv.capture_arkiv_event(
      "arkiv_question_answered", {"companyId": str(doc["company_id"]), "userId": str(user_id), "fields": len(settled), "schema_type": current["schema_type"]}
    )
    return await _save_extraction(
      session,
      document_id,
      schema_type=current["schema_type"],
      schema_version=current["schema_version"],
      activity_id=activity_id,
      supersedes_id=current["id"],
      extraction_pass="human",
      payload=payload,
      checks=checks,
      review_fields=review_fields,
    )
  except Exception as e:
    return _failure(e)


def _or_empty(readings: Any) -> list[Any]:
  return readings if readings is not None else []


def _prototype_key(name: str) -> bool:
  """`name in kinds` answering true through Object.prototype (`__proto__` aside, see record_human_fields)."""
  return name != "__proto__" and is_object_prototype_key(name)


async def _read(session: AsyncSession, what: str, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  fetched = await repository.fetch(session, sql, params)
  if fetched.error is not None:
    raise RuntimeError(f"{what} failed: {fetched.error.get('message')}")
  return fetched.rows


async def _load_document(session: AsyncSession, document_id: str) -> dict[str, Any] | None:
  rows = await _read(
    session,
    "document fetch",
    "SELECT id, company_id, file_name, doc_type, admission_state FROM document_attachments WHERE id = CAST(CAST(:id AS text) AS uuid)",
    {"id": document_id},
  )
  return rows[0] if rows else None


async def _load_current_extraction(session: AsyncSession, document_id: str) -> dict[str, Any] | None:
  rows = await _read(
    session,
    "extraction fetch",
    """
      SELECT id, schema_type, schema_version, pass, payload, validation, review_fields
      FROM document_extractions WHERE document_id = CAST(CAST(:id AS text) AS uuid) AND is_current = true
    """,
    {"id": document_id},
  )
  return rows[0] if rows else None


async def _load_pages(session: AsyncSession, document_id: str) -> list[PageText]:
  rows = await _read(
    session,
    "pages fetch",
    "SELECT page_no, text, words FROM document_pages WHERE document_id = CAST(CAST(:id AS text) AS uuid) ORDER BY page_no ASC",
    {"id": document_id},
  )
  return [{"pageNo": r["page_no"], "text": r["text"], "words": r["words"]} for r in rows]


async def _register_schema(session: AsyncSession, definition: ExtractionSchemaDef) -> None:
  await _read(
    session,
    "schema register",
    """
      INSERT INTO extraction_schemas (schema_type, version, json_schema, field_kinds)
      VALUES (:t, :v, CAST(:j AS jsonb), CAST(:k AS jsonb))
      ON CONFLICT (schema_type, version) DO NOTHING
    """,
    {"t": definition["schemaType"], "v": definition["version"], "j": js_stringify(json_schema_for(definition)), "k": js_stringify(field_kinds(definition))},
  )


async def _save_extraction(
  session: AsyncSession,
  document_id: str,
  *,
  schema_type: str,
  schema_version: int,
  activity_id: str,
  supersedes_id: Any,
  extraction_pass: Literal["consensus", "human"],
  payload: Payload,
  checks: list[CheckFailure],
  review_fields: list[str],
) -> ExtractOutcome:
  try:
    extraction_id = await repository.save_document_extraction(
      session,
      document_id=document_id,
      supersedes_id=supersedes_id,
      activity_id=activity_id,
      schema_type=schema_type,
      schema_version=schema_version,
      extraction_pass=extraction_pass,
      payload=js_stringify(to_js_value(payload)),
      validation=js_stringify(to_js_value(checks)),
      review_fields=review_fields,
    )
  except Exception as e:
    raise RuntimeError(f"extraction save failed: {_message(e)}") from e
  return {"status": "extracted", "extractionId": extraction_id, "schemaType": schema_type, "reviewFields": review_fields}


# Sample every twentieth settled record (5 %) until a type earns less: its most important field goes to a person, so
# auto-settled fields are measured, not trusted.
AUDIT_ONE_IN = 20


def audit_sample(document_id: str, definition: ExtractionSchemaDef, review_fields: list[str], one_in: int = AUDIT_ONE_IN) -> str | None:
  if review_fields:
    return None
  acting = acting_fields(definition["schemaType"])
  if not acting:
    return None
  bucket = int(hashlib.sha256(document_id.encode("utf-8")).hexdigest()[:8], 16) % max(1, one_in)
  if bucket != 0:
    return None
  chosen = next((f for f in definition["fields"] if f.get("required") and f["name"] in acting), None) or next(
    (f for f in definition["fields"] if f["name"] in acting), None
  )
  return chosen["name"] if chosen is not None else None


async def _autonomy_level(session: AsyncSession, company_id: str, schema_type: str) -> int:
  """The company's earned level for a document type (phase 6); 0 until the nightly lint has counted enough audits."""
  rows = await _read(
    session,
    "autonomy fetch",
    "SELECT level FROM arkiv_autonomy WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND schema_type = :t",
    {"c": company_id, "t": schema_type},
  )
  return rows[0]["level"] if rows and rows[0]["level"] is not None else 0


def _skip(reason: SkipReason) -> ExtractOutcome:
  return {"status": "skipped", "reason": reason}


def _message(e: BaseException) -> str:
  message = getattr(e, "message", None)
  if isinstance(message, str):
    return message
  orig = getattr(e, "orig", None)
  return str(orig) if orig is not None else str(e)


def _failure(e: BaseException) -> ExtractOutcome:
  reason = js_slice(_message(e), 300)
  # The queue waits out a provider outage instead of spending the job's attempts on it.
  return {"status": "error", "reason": f"{PROVIDER_UNAVAILABLE}: {reason}" if classify_extraction_error(e) == "provider_unavailable" else reason}
