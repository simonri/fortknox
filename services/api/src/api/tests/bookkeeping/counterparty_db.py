"""categorization_templates rows for the counterparty-template tests (bookkeeping.api.04): where Accounted's tests
queued a template into a supabase mock, these insert it into the real table; where they queued a write error, the
database refuses the write (a temporary trigger, rolled back with the test transaction)."""

import json
from typing import Any
from uuid import UUID, uuid4

from api.bookkeeping.rows import pg_row
from api.tests.fixtures.accounted_rows import make_categorization_template
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_COLUMNS = (
  "counterparty_name",
  "counterparty_aliases",
  "debit_account",
  "credit_account",
  "vat_treatment",
  "vat_account",
  "category",
  "occurrence_count",
  "confidence",
  "last_seen_date",
  "source",
  "line_pattern",
  "is_active",
  "default_dimensions",
  "corrections",
  "mode",
)
_CASTS = {
  "counterparty_aliases": "CAST(:counterparty_aliases AS text[])",
  "last_seen_date": "CAST(CAST(:last_seen_date AS text) AS date)",
  "line_pattern": "CAST(:line_pattern AS jsonb)",
  "default_dimensions": "CAST(:default_dimensions AS jsonb)",
}


async def insert_template(session: AsyncSession, company_id: UUID, **overrides: Any) -> dict[str, Any]:
  """makeCategorizationTemplate(overrides) as a row of the company (a fresh uuid id), read back as PostgREST JSON."""
  overrides.pop("id", None)
  template = make_categorization_template(**overrides)
  values = {c: template.get(c) for c in _COLUMNS}
  values["line_pattern"] = json.dumps(values["line_pattern"]) if values["line_pattern"] is not None else None
  values["default_dimensions"] = json.dumps(template.get("default_dimensions") or {})
  # The rules ladder's mode ('auto' is a rule the person set to book on its own); the column default otherwise.
  values["mode"] = template.get("mode") or "propose"
  row = (
    (
      await session.execute(
        text(
          f"INSERT INTO categorization_templates (id, company_id, {', '.join(_COLUMNS)}) "
          + f"VALUES (:id, :company_id, {', '.join(_CASTS.get(c, ':' + c) for c in _COLUMNS)}) RETURNING *"
        ),
        {"id": uuid4(), "company_id": company_id, **values},
      )
    )
    .mappings()
    .one()
  )
  return pg_row(row)


async def template_rows(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(text("SELECT * FROM categorization_templates WHERE company_id = :c ORDER BY created_at, counterparty_name"), {"c": company_id})
  return [pg_row(r) for r in rows.mappings()]


async def template_row(session: AsyncSession, template_id: str) -> dict[str, Any]:
  row = (await session.execute(text("SELECT * FROM categorization_templates WHERE id = CAST(:id AS uuid)"), {"id": template_id})).mappings().one()
  return pg_row(row)


async def refuse_template_writes(session: AsyncSession, message: str) -> None:
  """Make the database refuse every insert/update of categorization_templates with `message` (the TS queued
  `{error: {message}}`)."""
  await session.execute(
    text(
      "CREATE FUNCTION pg_temp.refuse_template_write() RETURNS trigger LANGUAGE plpgsql AS "
      + f"$$ BEGIN RAISE EXCEPTION '{message.replace(chr(39), chr(39) * 2)}'; END $$"
    )
  )
  await session.execute(
    text(
      "CREATE TRIGGER refuse_template_write BEFORE INSERT OR UPDATE ON categorization_templates FOR EACH ROW EXECUTE FUNCTION pg_temp.refuse_template_write()"
    )
  )
