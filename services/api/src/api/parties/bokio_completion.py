"""Port of the `claim_bokio_supplier_completion(p_company_id, p_consent_id, p_run_id, p_start, p_release)` RPC
(db_objects: parties, python_service; SECURITY DEFINER, migration 20260922172815_bokio_supplier_completion). Its
callers are the arcim migration's Bokio supplier recovery worker
(src/extensions/general/arcim-migration/lib/complete-bokio-supplier-invoices.ts, import_export), which takes the
company's completion lease before calling `complete_bokio_supplier_invoice` (purchasing) and releases it after.

Recovery is opt-in: a company is enrolled only by an explicit start (`start=True`), never by a plain claim. A claim
returns `{"claimed": False}` for a company not enrolled or whose lease is still live, refuses a work row whose consent
or Bokio account key changed (MIGRATION_SOURCE_IDENTITY_CHANGED), and otherwise takes a 4-minute lease for the run:
`{"claimed": True, "account_key": ...}`. `release=True` drops the run's lease and backs the work off a minute:
`{"released": bool}`.

Caller rule, as record_bokio_upload (api.common.bokio_uploads): Accounted let the service role through and otherwise
required an owner/admin/member membership (42501 FORBIDDEN, also for a caller without auth.uid()). Fortknox's trusted
server path is a caller without a user (`app.current_user_id() IS NULL`), so a signed-in caller must hold one of
those roles and a user-less caller is the service role.

The function-level `SET statement_timeout = '8s'` / `SET lock_timeout = '1s'` are kept: the body runs in a savepoint
with both set transaction-locally and the caller's values restored on the way out. A failure rolls back the savepoint,
which also reverts the settings and the partial writes (the enrolment insert of a start that then fails).
"""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class BokioCompletionError(Exception):
  """One of the RPC's RAISE EXCEPTIONs: FORBIDDEN (42501), BOKIO_CONSENT_NOT_FOUND and MIGRATION_SOURCE_IDENTITY_CHANGED
  (P0001, plpgsql's bare RAISE)."""

  def __init__(self, message: str, sqlstate: str = "P0001") -> None:
    super().__init__(message)
    self.sqlstate = sqlstate


async def claim_bokio_supplier_completion(
  session: AsyncSession, company_id: UUID, consent_id: UUID, run_id: UUID, start: bool = False, release: bool = False
) -> dict[str, Any]:
  async with session.begin_nested():
    previous = (await session.execute(text("SELECT current_setting('statement_timeout') AS st, current_setting('lock_timeout') AS lt"))).one()
    await session.execute(text("SELECT set_config('statement_timeout', '8s', true), set_config('lock_timeout', '1s', true)"))
    result = await _claim(session, company_id, consent_id, run_id, start, release)
    await session.execute(
      text("SELECT set_config('statement_timeout', :st, true), set_config('lock_timeout', :lt, true)"),
      {"st": previous.st, "lt": previous.lt},
    )
  return result


async def _claim(session: AsyncSession, company_id: UUID, consent_id: UUID, run_id: UUID, start: bool, release: bool) -> dict[str, Any]:
  caller = (
    await session.execute(
      text("""
        SELECT app.current_user_id() AS uid,
               app.current_user_id() IS NULL OR EXISTS (
                 SELECT 1 FROM company_members
                  WHERE company_id = :c AND user_id = app.current_user_id() AND role IN ('owner', 'admin', 'member')
               ) AS allowed
      """),
      {"c": company_id},
    )
  ).one()
  if not caller.allowed:
    raise BokioCompletionError("FORBIDDEN", "42501")

  if release:
    released = await session.execute(
      text("""
        UPDATE bokio_supplier_completion_work SET run_id = NULL, lease_until = NULL, next_attempt_at = now() + interval '1 minute'
         WHERE company_id = :c AND consent_id = :consent AND run_id = :run
      """),
      {"c": company_id, "consent": consent_id, "run": run_id},
    )
    return {"released": bool(released.rowcount)}  # type: ignore[attr-defined]

  consent = (
    await session.execute(
      text("""
        SELECT (SELECT cm.user_id FROM company_members cm WHERE cm.company_id = pc.company_id AND cm.role = 'owner'
                 ORDER BY cm.user_id LIMIT 1) AS user_id,
               COALESCE(NULLIF(regexp_replace(pc.org_number, '[^[:alnum:]]', '', 'g'), ''), NULLIF(t.provider_company_id, ''), pc.id::text)
                 AS account_key
          FROM provider_consents pc JOIN provider_consent_tokens t ON t.consent_id = pc.id
         WHERE pc.id = :consent AND pc.company_id = :c AND pc.provider = 'bokio' AND pc.status IN (0, 1)
         LIMIT 1
      """),
      {"consent": consent_id, "c": company_id},
    )
  ).one_or_none()
  if consent is None:
    raise BokioCompletionError("BOKIO_CONSENT_NOT_FOUND")

  if start:
    await session.execute(
      text("""
        INSERT INTO bokio_supplier_completion_work (company_id, user_id, consent_id, account_key)
        VALUES (:c, :u, :consent, :k) ON CONFLICT (company_id) DO NOTHING
      """),
      {"c": company_id, "u": caller.uid if caller.uid is not None else consent.user_id, "consent": consent_id, "k": consent.account_key},
    )

  work = (
    await session.execute(
      text("""
        SELECT consent_id, account_key, lease_until > clock_timestamp() AS leased
          FROM bokio_supplier_completion_work WHERE company_id = :c FOR UPDATE
      """),
      {"c": company_id},
    )
  ).one_or_none()
  if work is None:
    return {"claimed": False}
  if work.consent_id != consent_id or work.account_key != consent.account_key:
    raise BokioCompletionError("MIGRATION_SOURCE_IDENTITY_CHANGED")
  # plpgsql's `IF w.lease_until > clock_timestamp()` is NULL (not taken) for a released lease.
  if work.leased:
    return {"claimed": False}
  await session.execute(
    text("UPDATE bokio_supplier_completion_work SET run_id = :run, lease_until = clock_timestamp() + interval '4 minutes' WHERE company_id = :c"),
    {"run": run_id, "c": company_id},
  )
  return {"claimed": True, "account_key": work.account_key}
