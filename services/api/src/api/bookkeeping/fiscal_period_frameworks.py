"""set_fiscal_period_framework: the K2/K3 framework of one räkenskapsår under BFNAR 2012:4 (the Python port of the
SQL RPC of migration 20261030040201, with its helper fiscal_period_framework_evidence; ported by tenancy.delta.01,
whose PATCH /company/current calls it through api.companies.accounting_framework_change).

The rule, as the SQL held it:
  - a company may always switch to K3; only a form that offers K3 can carry it (aktiebolag, bostadsrättsförening);
  - a bostadsrättsförening may not apply K2 for a year BFNAR 2025:2 applies to;
  - the year must be open: not closed, not locked, its bookkeeping not locked through its last day, and no
    årsredovisning version past draft;
  - a switch from K3 to K2 is judged against the previous årsredovisning's framework (the previous year's record when
    reliable, else as stated), needs its reasons (punkt 3), and after an earlier K2 year särskilda skäl (punkt 2);
  - the change cascades to later years that only followed this one, and the company default follows the latest year.

Refusals are returned as `{ok: False, code}`, as the RPC returned them; the caller maps the codes.
"""

from datetime import date, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_LOCKED_REPORT_STATUSES = "('ready_for_signature', 'signed', 'filed', 'registered')"
_RELIABLE_SOURCES = ("election", "annual_report", "previous_year")


def _refused(code: str) -> dict[str, Any]:
  return {"ok": False, "code": code}


async def _has_locked_report(session: AsyncSession, fiscal_period_id: UUID, company_id: UUID | None = None) -> bool:
  company_filter = "AND v.company_id = :c" if company_id is not None else ""
  return bool(
    (
      await session.execute(
        text(f"""
          SELECT EXISTS (
            SELECT 1 FROM annual_report_versions v
            WHERE v.fiscal_period_id = :p {company_filter} AND v.status IN {_LOCKED_REPORT_STATUSES}
          )
        """),
        {"p": fiscal_period_id, **({"c": company_id} if company_id is not None else {})},
      )
    ).scalar_one()
  )


async def set_fiscal_period_framework(
  session: AsyncSession,
  *,
  company_id: UUID,
  fiscal_period_id: UUID,
  framework: str | None,
  user_id: UUID | None,
  change_reason: str | None = None,
  previously_applied_k2: bool | None = None,
  special_reasons_confirmed: bool | None = None,
  dry_run: bool = False,
  previous_year_framework: str | None = None,
) -> dict[str, Any]:
  """Set the framework of one year and cascade it; the RPC's jsonb result. `user_id` is the acting user, who must
  be an owner or admin of the company (the RPC's auth.uid() arm; there is no service-role door here)."""
  actor = user_id
  if actor is None:
    return _refused("FRAMEWORK_FORBIDDEN")
  role = (
    await session.execute(text("SELECT role FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": company_id, "u": actor})
  ).scalar_one_or_none()
  if role not in ("owner", "admin"):
    return _refused("FRAMEWORK_FORBIDDEN")

  if framework is None or framework not in ("k2", "k3"):
    return _refused("FRAMEWORK_INVALID")
  if previous_year_framework is not None and previous_year_framework not in ("k2", "k3", "none"):
    return _refused("FRAMEWORK_INVALID")
  reason = (change_reason or "").strip(" ") or None

  entity_type = (await session.execute(text("SELECT entity_type FROM companies WHERE id = :c"), {"c": company_id})).scalar_one_or_none()
  if framework == "k3" and entity_type not in ("aktiebolag", "bostadsrattsforening"):
    return _refused("FRAMEWORK_FORM_UNSUPPORTED")

  # One change per company at a time: the cascade and the company default read the other years.
  await session.execute(
    text("SELECT pg_advisory_xact_lock(hashtextextended('fiscal_period_frameworks:' || CAST(CAST(:c AS uuid) AS text), 0))"), {"c": company_id}
  )

  period = (
    await session.execute(
      text("""
        SELECT id, period_start, period_end, is_closed, locked_at, previous_period_id FROM fiscal_periods
        WHERE id = :p AND company_id = :c
      """),
      {"p": fiscal_period_id, "c": company_id},
    )
  ).one_or_none()
  if period is None:
    return _refused("FRAMEWORK_PERIOD_NOT_FOUND")

  # A bostadsrättsförening may not apply K2 for a year BFNAR 2025:2 applies to: one that starts after 2025-12-31, or
  # a first, extended year that starts after 2025-06-30 and ends on 2026-12-31 or later.
  if (
    framework == "k2"
    and entity_type == "bostadsrattsforening"
    and (period.period_start > date(2025, 12, 31) or (period.period_start > date(2025, 6, 30) and period.period_end >= date(2026, 12, 31)))
  ):
    return _refused("FRAMEWORK_K2_NOT_ALLOWED")

  locked_through: date | None = (
    await session.execute(text("SELECT bookkeeping_locked_through FROM company_settings WHERE company_id = :c"), {"c": company_id})
  ).scalar_one_or_none()
  if bool(period.is_closed) or period.locked_at is not None or (locked_through is not None and locked_through >= period.period_end):
    return _refused("FRAMEWORK_PERIOD_CLOSED")

  if await _has_locked_report(session, fiscal_period_id, company_id):
    return _refused("FRAMEWORK_REPORT_LOCKED")

  row = (
    await session.execute(text("SELECT id, framework, source FROM fiscal_period_frameworks WHERE fiscal_period_id = :p FOR UPDATE"), {"p": fiscal_period_id})
  ).one_or_none()
  if row is None:
    # A period created before the seed trigger existed in this database: start it as the backfill would
    # (fiscal_period_framework_evidence: the locked årsredovisning's framework, else the company default).
    row = (
      await session.execute(
        text(f"""
          INSERT INTO fiscal_period_frameworks (company_id, fiscal_period_id, framework, source)
          SELECT :c, fp.id, coalesce(locked.framework, c.accounting_framework),
                 CASE WHEN locked.framework IS NOT NULL THEN 'annual_report' ELSE 'company_default' END
            FROM fiscal_periods fp
            JOIN companies c ON c.id = fp.company_id
            LEFT JOIN LATERAL (
              SELECT v.framework FROM annual_report_versions v
              WHERE v.company_id = fp.company_id AND v.fiscal_period_id = fp.id AND v.status IN {_LOCKED_REPORT_STATUSES}
              ORDER BY v.version_number DESC, v.created_at DESC
              LIMIT 1
            ) locked ON true
           WHERE fp.id = :p
          RETURNING id, framework, source
        """),
        {"c": company_id, "p": fiscal_period_id},
      )
    ).one()

  previous = (
    await session.execute(
      text("""
        SELECT f.framework, f.source
          FROM fiscal_period_frameworks f
          JOIN fiscal_periods p ON p.id = f.fiscal_period_id
         WHERE p.company_id = :c
           AND p.id <> :p
           AND (p.id = :prev OR p.period_end = :day_before)
         ORDER BY coalesce(p.id = :prev, false) DESC, p.period_end DESC
         LIMIT 1
      """),
      {"c": company_id, "p": fiscal_period_id, "prev": period.previous_period_id, "day_before": period.period_start - timedelta(days=1)},
    )
  ).one_or_none()
  previous_year = previous.framework if previous is not None else None

  # The previous årsredovisning's framework, for a year moving to K2.
  previous_basis: str | None = None
  stated: str | None = None
  if framework == "k2":
    if previous is not None and previous.source in _RELIABLE_SOURCES:
      previous_basis = previous.framework
    elif previous_year_framework is not None:
      # "No previous årsredovisning" contradicts a previous year in the books.
      if previous_year_framework == "none" and previous is not None:
        return _refused("FRAMEWORK_INVALID")
      stated = previous_year_framework
      previous_basis = previous_year_framework
    elif row.framework == "k3":
      return _refused("FRAMEWORK_PREVIOUS_YEAR_UNKNOWN")

  is_k3_to_k2 = framework == "k2" and previous_basis == "k3"
  applied_k2: bool | None = None
  if is_k3_to_k2:
    if reason is None:
      return _refused("FRAMEWORK_REASON_REQUIRED")
    earlier_k2 = (
      await session.execute(
        text("""
          SELECT EXISTS (
            SELECT 1 FROM fiscal_period_frameworks f JOIN fiscal_periods p ON p.id = f.fiscal_period_id
            WHERE p.company_id = :c AND p.period_start < :start AND f.framework = 'k2'
              AND f.source IN ('election', 'annual_report', 'previous_year')
          )
        """),
        {"c": company_id, "start": period.period_start},
      )
    ).scalar_one()
    applied_k2 = True if earlier_k2 else previously_applied_k2
    if applied_k2 is None:
      return _refused("FRAMEWORK_PREVIOUS_K2_UNKNOWN")
    if applied_k2 and special_reasons_confirmed is not True:
      return _refused("FRAMEWORK_SPECIAL_REASONS_REQUIRED")

  if dry_run:
    return {
      "ok": True,
      "dry_run": True,
      "changed": row.framework != framework or row.source != "election",
      "framework": framework,
      "previous_framework": row.framework,
      "previous_year_framework": previous_year,
      "previous_year_basis": previous_basis,
      "k3_to_k2": is_k3_to_k2,
      "fiscal_period_id": str(fiscal_period_id),
    }

  await session.execute(
    text("""
      UPDATE fiscal_period_frameworks
         SET framework = :f, source = 'election', previous_framework = :prev_f,
             change_reason = :reason, previously_applied_k2 = :applied, special_reasons_confirmed = :special,
             stated_previous_year_framework = :stated, user_id = :u, decided_at = now()
       WHERE id = :id
    """),
    {
      "f": framework,
      "prev_f": row.framework,
      "reason": reason if is_k3_to_k2 else None,
      "applied": applied_k2 if is_k3_to_k2 else None,
      "special": bool(special_reasons_confirmed) if is_k3_to_k2 else None,
      "stated": stated,
      "u": actor,
      "id": row.id,
    },
  )

  # Later years that only followed move with this one, in order, until one was elected or may not change any more.
  later_years = (
    await session.execute(
      text("""
        SELECT p.id AS period_id, p.is_closed, p.locked_at, p.period_end, f.id AS row_id, f.source, f.framework
          FROM fiscal_periods p JOIN fiscal_period_frameworks f ON f.fiscal_period_id = p.id
         WHERE p.company_id = :c AND p.period_start > :start
         ORDER BY p.period_start
      """),
      {"c": company_id, "start": period.period_start},
    )
  ).all()
  cascaded: list[str] = []
  for later in later_years:
    if (
      later.source == "election"
      or bool(later.is_closed)
      or later.locked_at is not None
      or (locked_through is not None and locked_through >= later.period_end)
      or await _has_locked_report(session, later.period_id)
    ):
      break
    if later.framework != framework:
      await session.execute(
        text("""
          UPDATE fiscal_period_frameworks
             SET framework = :f, source = 'previous_year', previous_framework = :prev_f, change_reason = NULL,
                 previously_applied_k2 = NULL, special_reasons_confirmed = NULL, stated_previous_year_framework = NULL, user_id = :u
           WHERE id = :id
        """),
        {"f": framework, "prev_f": later.framework, "u": actor, "id": later.row_id},
      )
      cascaded.append(str(later.period_id))

  # The default for the next new year, and for the readers still on the company column: the latest year's framework.
  latest = (
    await session.execute(
      text("""
        SELECT f.framework FROM fiscal_period_frameworks f JOIN fiscal_periods p ON p.id = f.fiscal_period_id
        WHERE p.company_id = :c ORDER BY p.period_start DESC LIMIT 1
      """),
      {"c": company_id},
    )
  ).scalar_one_or_none()
  await session.execute(
    text("UPDATE companies SET accounting_framework = :f WHERE id = :c AND accounting_framework IS DISTINCT FROM :f"), {"f": latest, "c": company_id}
  )

  return {
    "ok": True,
    "changed": row.framework != framework,
    "framework": framework,
    "previous_framework": row.framework,
    "previous_year_framework": previous_year,
    "previous_year_basis": previous_basis,
    "k3_to_k2": is_k3_to_k2,
    "fiscal_period_id": str(fiscal_period_id),
    "cascaded_period_ids": cascaded,
    "company_framework": latest,
  }
