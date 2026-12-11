"""Legal-form correction while the books are empty (port of the `correct_company_entity_type` RPC, db_objects:
tenancy, python_service; ported by tenancy.api.01 for PATCH /company/current).

Owner-only. A company with any verifikat, invoice or supplier invoice, with custom accounts, or with mapping,
dimension or categorization rules or budget amounts referring to the seeded chart is refused; otherwise the seeded chart is replaced
by the new form's, the form (and framework) written, and the change audit-logged.
"""

import json
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts import service as accounts_service
from api.companies.entity_type import ENTITY_TYPES


class EntityTypeChangeRaced(Exception):
  """A journal entry was posted during the correction (sqlstate 40001 in the SQL original)."""

  sqlstate = "40001"


async def _count(session: AsyncSession, sql: str, company_id: UUID) -> int:
  return int((await session.execute(text(sql), {"c": company_id})).scalar_one())


async def correct_company_entity_type(
  session: AsyncSession, user_id: UUID | None, company_id: UUID, entity_type: str | None, accounting_framework: str | None = None
) -> dict[str, Any]:
  if user_id is None:
    return {"ok": False, "code": "ENTITY_TYPE_CHANGE_FORBIDDEN"}
  # supported_entity_types() (db_objects: workspace) is the four ENTITY_TYPES.
  if entity_type is None or entity_type not in ENTITY_TYPES:
    return {"ok": False, "code": "ENTITY_TYPE_CHANGE_UNSUPPORTED"}

  role = (
    await session.execute(text("SELECT role FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": company_id, "u": user_id})
  ).scalar_one_or_none()
  if role is None:
    return {"ok": False, "code": "ENTITY_TYPE_CHANGE_NOT_FOUND"}
  if role != "owner":
    return {"ok": False, "code": "ENTITY_TYPE_CHANGE_FORBIDDEN"}

  company = (
    await session.execute(text("SELECT entity_type, accounting_framework, archived_at FROM companies WHERE id = :c FOR UPDATE"), {"c": company_id})
  ).one_or_none()
  if company is None or company.archived_at is not None:
    return {"ok": False, "code": "ENTITY_TYPE_CHANGE_NOT_FOUND"}

  if company.entity_type == entity_type:
    if accounting_framework is not None:
      await session.execute(text("UPDATE companies SET accounting_framework = :f WHERE id = :c"), {"f": accounting_framework, "c": company_id})
    return {"ok": True, "changed": False, "entity_type": entity_type}

  # Serialise corrections of the same company and prove the books are empty.
  await session.execute(
    text("SELECT pg_advisory_xact_lock(hashtextextended('correct_company_entity_type:' || CAST(CAST(:c AS uuid) AS text), 0))"), {"c": company_id}
  )
  await session.execute(text("SELECT 1 FROM chart_of_accounts WHERE company_id = :c FOR UPDATE"), {"c": company_id})

  entries = await _count(session, "SELECT count(*) FROM journal_entries WHERE company_id = :c", company_id)
  invoices = await _count(session, "SELECT count(*) FROM invoices WHERE company_id = :c", company_id)
  supplier = await _count(session, "SELECT count(*) FROM supplier_invoices WHERE company_id = :c", company_id)
  if entries > 0 or invoices > 0 or supplier > 0:
    return {
      "ok": False,
      "code": "ENTITY_TYPE_CHANGE_BOOKS_NOT_EMPTY",
      "journal_entries": entries,
      "invoices": invoices,
      "supplier_invoices": supplier,
    }

  custom = await _count(session, "SELECT count(*) FROM chart_of_accounts WHERE company_id = :c AND is_system_account IS DISTINCT FROM true", company_id)
  if custom > 0:
    return {"ok": False, "code": "ENTITY_TYPE_CHANGE_CUSTOM_ACCOUNTS", "custom_accounts": custom}

  configured = await _count(
    session,
    """
      SELECT (SELECT count(*) FROM mapping_rules WHERE company_id = :c)
           + (SELECT count(*) FROM account_dimension_rules WHERE company_id = :c)
           + (SELECT count(*) FROM categorization_templates WHERE company_id = :c)
           -- Budget amounts name accounts of the chart this replaces (accounted#134).
           + (SELECT count(*) FROM budget_lines WHERE company_id = :c)
    """,
    company_id,
  )
  if configured > 0:
    return {"ok": False, "code": "ENTITY_TYPE_CHANGE_CONFIGURED_ACCOUNTS", "configured_references": configured}

  removed = (await session.execute(text("DELETE FROM chart_of_accounts WHERE company_id = :c"), {"c": company_id})).rowcount  # type: ignore[attr-defined]

  # Second look after the delete: a verifikat committed since the first count would reference deleted accounts.
  if await _count(session, "SELECT count(*) FROM journal_entries WHERE company_id = :c", company_id) > 0:
    raise EntityTypeChangeRaced("correct_company_entity_type: a journal entry was posted during the correction")

  await session.execute(
    text("UPDATE companies SET entity_type = :e, accounting_framework = COALESCE(:f, accounting_framework) WHERE id = :c"),
    {"e": entity_type, "f": accounting_framework, "c": company_id},
  )
  await session.execute(text("UPDATE company_settings SET entity_type = :e WHERE company_id = :c"), {"e": entity_type, "c": company_id})
  await accounts_service.seed_chart_of_accounts(session, company_id, entity_type)

  await session.execute(
    text("""
      INSERT INTO audit_log (user_id, company_id, action, table_name, record_id, actor_id, old_state, new_state, description)
      VALUES (:u, :c, 'UPDATE', 'companies', :c, :u, CAST(:old AS jsonb), CAST(:new AS jsonb),
              'Legal form corrected by the owner while the books were empty; seeded chart replaced')
    """),
    {
      "u": user_id,
      "c": company_id,
      "old": json.dumps({"entity_type": company.entity_type, "accounting_framework": company.accounting_framework}),
      "new": json.dumps(
        {
          "entity_type": entity_type,
          "accounting_framework": accounting_framework if accounting_framework is not None else company.accounting_framework,
          "replaced_system_accounts": removed,
        }
      ),
    },
  )

  return {
    "ok": True,
    "changed": True,
    "entity_type": entity_type,
    "previous_entity_type": company.entity_type,
    "replaced_system_accounts": removed,
  }
