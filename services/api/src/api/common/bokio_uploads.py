"""Port of the `record_bokio_upload(p_company_id, p_consent_id, p_upload_id, p_document_id)` RPC (db_objects: platform,
python_service; SECURITY DEFINER). Its caller is the Bokio underlag import of the arcim migration
(src/extensions/general/arcim-migration/lib/import-documents.ts, import_export), once per Bokio receipt.

It records which archived document a Bokio upload became (a `migration_source_records` row, resource `uploads`), and
completes every migrated supplier invoice whose upload references now all resolve to one retained document.

Caller rule: Accounted let the service role through and otherwise required an owner/admin/member membership of the
company (42501 FORBIDDEN, which also refused a caller without auth.uid()). Fortknox's trusted server path is a caller
without a user (`app.current_user_id() IS NULL`, as for the quota and numbering RPCs, DECISIONS 2026-11-15), so a
signed-in caller must hold one of those roles and a user-less caller is the service role.

The function-level `SET statement_timeout = '8s'` / `SET lock_timeout = '1s'` apply to every caller, so they are kept:
the body runs in a savepoint with both set transaction-locally and the caller's values restored on the way out, as a
function's SET clause is undone on exit. Under contention (a concurrent `complete_bokio_supplier_invoice` holding the
supplier_invoices row) the `FOR UPDATE OF si` fails after 1s with 55P03, as in Accounted. A failure rolls back the
savepoint, which also reverts the settings and the function's partial writes.
"""

import json
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class BokioUploadError(Exception):
  """One of the RPC's RAISE EXCEPTIONs: FORBIDDEN (42501), BOKIO_UPLOAD_INVALID and BOKIO_UPLOAD_IDENTITY_CONFLICT
  (P0001, plpgsql's bare RAISE)."""

  def __init__(self, message: str, sqlstate: str = "P0001") -> None:
    super().__init__(message)
    self.sqlstate = sqlstate


async def _one(session: AsyncSession, sql: str, **params: Any) -> Any:
  return (await session.execute(text(sql), params)).one_or_none()


async def record_bokio_upload(session: AsyncSession, company_id: UUID, consent_id: UUID, upload_id: str, document_id: UUID) -> None:
  async with session.begin_nested():
    previous = (await session.execute(text("SELECT current_setting('statement_timeout') AS st, current_setting('lock_timeout') AS lt"))).one()
    await session.execute(text("SELECT set_config('statement_timeout', '8s', true), set_config('lock_timeout', '1s', true)"))
    await _record(session, company_id, consent_id, upload_id, document_id)
    await session.execute(
      text("SELECT set_config('statement_timeout', :st, true), set_config('lock_timeout', :lt, true)"),
      {"st": previous.st, "lt": previous.lt},
    )


async def _record(session: AsyncSession, company_id: UUID, consent_id: UUID, upload_id: str, document_id: UUID) -> None:
  caller = await _one(
    session,
    """
    SELECT app.current_user_id() AS uid,
           app.current_user_id() IS NULL OR EXISTS (
             SELECT 1 FROM company_members
              WHERE company_id = :c AND user_id = app.current_user_id() AND role IN ('owner', 'admin', 'member')
           ) AS allowed
    """,
    c=company_id,
  )
  if not caller.allowed:
    raise BokioUploadError("FORBIDDEN", "42501")

  consent = await _one(
    session,
    """
    SELECT (SELECT cm.user_id FROM company_members cm WHERE cm.company_id = pc.company_id AND cm.role = 'owner'
             ORDER BY cm.user_id LIMIT 1) AS user_id,
           COALESCE(NULLIF(regexp_replace(pc.org_number, '[^[:alnum:]]', '', 'g'), ''), NULLIF(t.provider_company_id, ''), pc.id::text)
             AS account_key
      FROM provider_consents pc JOIN provider_consent_tokens t ON t.consent_id = pc.id
     WHERE pc.id = :consent AND pc.company_id = :c AND pc.provider = 'bokio' AND pc.status IN (0, 1)
     LIMIT 1
    """,
    consent=consent_id,
    c=company_id,
  )
  document_linked = (
    await session.execute(
      text("SELECT EXISTS (SELECT 1 FROM document_attachments WHERE id = :d AND company_id = :c AND journal_entry_id IS NOT NULL)"),
      {"d": document_id, "c": company_id},
    )
  ).scalar_one()
  if consent is None or not upload_id or not document_linked:
    raise BokioUploadError("BOKIO_UPLOAD_INVALID")

  actor_id = caller.uid if caller.uid is not None else consent.user_id
  account_key = consent.account_key
  await session.execute(
    text("""
      INSERT INTO migration_source_records (company_id, user_id, provider, account_key, resource, source_id, target_id)
      VALUES (:c, :u, 'bokio', :k, 'uploads', :upload, :d)
      ON CONFLICT (company_id, provider, account_key, resource, source_id) DO NOTHING
    """),
    {"c": company_id, "u": actor_id, "k": account_key, "upload": upload_id, "d": document_id},
  )
  existing = (
    await session.execute(
      text("""
        SELECT target_id FROM migration_source_records
         WHERE company_id = :c AND provider = 'bokio' AND account_key = :k AND resource = 'uploads' AND source_id = :upload
      """),
      {"c": company_id, "k": account_key, "upload": upload_id},
    )
  ).scalar_one_or_none()
  # plpgsql's `existing <> p_document_id` is NULL (no raise) when no row is found.
  if existing is not None and existing != document_id:
    raise BokioUploadError("BOKIO_UPLOAD_IDENTITY_CONFLICT")

  # A document becomes primary only after every reference resolves, and all references resolve to the same retained
  # attachment. Partial imports wait.
  candidates = await session.execute(
    text("""
      SELECT si.id, m.source_metadata FROM supplier_invoices si
        JOIN migration_source_records m ON m.target_id = si.id AND m.company_id = si.company_id
       WHERE si.company_id = :c AND si.document_id IS NULL AND m.provider = 'bokio'
         AND m.account_key = :k AND m.resource = 'supplierInvoices'
         AND m.source_metadata->'upload_ids' ? :upload
       ORDER BY si.id FOR UPDATE OF si
    """),
    {"c": company_id, "k": account_key, "upload": upload_id},
  )
  for candidate in candidates.all():
    resolution = await _one(
      session,
      """
      SELECT (SELECT count(DISTINCT value) FROM jsonb_array_elements_text(CAST(:meta AS jsonb)->'upload_ids')) AS expected_count,
             count(DISTINCT m.source_id) AS resolved_count,
             array_agg(DISTINCT m.target_id) AS document_ids
        FROM migration_source_records m JOIN document_attachments d ON d.id = m.target_id AND d.company_id = :c
       WHERE m.company_id = :c AND m.provider = 'bokio' AND m.account_key = :k AND m.resource = 'uploads'
         AND CAST(:meta AS jsonb)->'upload_ids' ? m.source_id
      """,
      meta=json.dumps(candidate.source_metadata),
      c=company_id,
      k=account_key,
    )
    document_ids = resolution.document_ids or []
    if resolution.expected_count > 0 and resolution.resolved_count == resolution.expected_count and len(document_ids) == 1:
      updated = await session.execute(
        text("UPDATE supplier_invoices SET document_id = :d WHERE id = :id AND document_id IS NULL"),
        {"d": document_ids[0], "id": candidate.id},
      )
      if updated.rowcount:  # type: ignore[attr-defined]
        await session.execute(
          text("""
            INSERT INTO processing_history (event_id, company_id, correlation_id, aggregate_type, aggregate_id, event_type,
                                            payload, payload_schema_version, actor, occurred_at)
            VALUES (gen_random_uuid(), :c, gen_random_uuid(), 'SupplierInvoice', :id, 'SupplierInvoiceCompleted',
                    jsonb_build_object('source', 'bokio-upload', 'provider', 'bokio', 'rule_version', 1,
                      'before', jsonb_build_object('document_id', NULL), 'after', jsonb_build_object('document_id', CAST(:d AS uuid))), 1,
                    jsonb_build_object('type', 'user', 'id', CAST(:actor AS uuid)), clock_timestamp())
          """),
          {"c": company_id, "id": candidate.id, "d": document_ids[0], "actor": actor_id},
        )
