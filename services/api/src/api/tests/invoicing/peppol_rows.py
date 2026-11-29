"""Rows and fakes the Peppol lifecycle tests share (invoicing.api.09): deliveries, registrations, inbound archive rows
and a configurable transport. Accounted's tests queued Supabase answers; here the rows are real."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from api.bookkeeping.rows import pg_row
from api.common.js_json import js_stringify
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.invoicing.conftest import insert_invoice
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def ensure_fiscal_period(session: AsyncSession, company: UUID, user_id: UUID) -> None:
  has_period = (await session.execute(text("SELECT 1 FROM fiscal_periods WHERE company_id = :c LIMIT 1"), {"c": company})).first()
  if has_period is None:
    await insert_fiscal_period(session, user_id, company)


async def insert_delivery(session: AsyncSession, company: UUID, user_id: UUID, **columns: Any) -> dict[str, Any]:
  """A peppol_deliveries row for a fresh issued invoice (submission_accepted at Qvalia unless overridden); the row as
  inserted (id, company_id, idempotency_key, ...)."""
  await ensure_fiscal_period(session, company, user_id)
  invoice_id = columns.pop("invoice_id", None) or await insert_invoice(
    session, company, user_id, status=columns.pop("invoice_status", "sent"), invoice_number=columns.pop("invoice_number", f"F{uuid4().hex[:6]}")
  )
  values: dict[str, Any] = {
    "company_id": company,
    "user_id": user_id,
    "invoice_id": invoice_id,
    "recipient_scheme": "0007",
    "recipient_identifier": "5560000000",
    "customization_id": "urn:cen.eu:en16931:2017",
    "profile_id": "urn:fdc:peppol.eu:2017:poacc:billing:01:1.0",
    "filename": "invoice.xml",
    "xml_payload": "<Invoice/>",
    "provider": "qvalia",
    "provider_submission_id": f"int-{uuid4().hex[:8]}",
    "status": "submission_accepted",
    "status_at": datetime.now(UTC),
    "submitted_at": datetime.now(UTC),
    **columns,
  }
  names = ", ".join(values)
  params = ", ".join(f":{k}" for k in values)
  row = (
    (
      await session.execute(
        text(f"""
          INSERT INTO peppol_deliveries ({names}, xml_sha256, retention_expires_at)
          VALUES ({params}, encode(sha256(convert_to(:xml_payload, 'UTF8')), 'hex'),
                  (SELECT p.retention_expires_at FROM fiscal_periods p WHERE p.company_id = :company_id ORDER BY p.period_end DESC LIMIT 1))
          RETURNING *
        """),
        values,
      )
    )
    .mappings()
    .one()
  )
  return dict(row)


async def insert_registration(session: AsyncSession, company: UUID, user_id: UUID | None, **columns: Any) -> dict[str, Any]:
  values: dict[str, Any] = {
    "company_id": company,
    "user_id": user_id,
    "provider": "qvalia",
    "participant_scheme": "0007",
    "participant_identifier": "5595386219",
    "status": "registered",
    **columns,
  }
  if values["status"] == "registered":
    values.setdefault("registered_at", datetime.now(UTC))
  if values["status"] == "deregistered":
    values.setdefault("deregistered_at", datetime.now(UTC))
  names = ", ".join(values)
  params = ", ".join(f":{k}" for k in values)
  row = (await session.execute(text(f"INSERT INTO peppol_registrations ({names}) VALUES ({params}) RETURNING *"), values)).mappings().one()
  return dict(row)


async def insert_inbound(session: AsyncSession, payload: dict[str, Any], **columns: Any) -> dict[str, Any]:
  """A peppol_inbound_documents row: the TS tests' row() defaults (the Qvalia invoice, received, not routed, XML
  archived), as the archive reads it back (pg_row)."""
  values: dict[str, Any] = {
    "provider": "qvalia",
    "provider_document_id": "a5845a11-4e5a-4700-bca3-e670a6cd8a79",
    "document_type": "Invoice",
    "document_id": "20267497",
    "issue_date": "2026-08-21",
    "due_date": "2026-09-20",
    "currency": "SEK",
    "payable_amount": 112,
    "sender_scheme": "0007",
    "sender_identifier": "5567321707",
    "sender_name": "Qvalia AB",
    "recipient_scheme": "0007",
    "recipient_identifier": "5595386219",
    "company_id": None,
    "status": "received",
    "inbox_item_id": None,
    "xml_document_id": None,
    "xml_payload": "<Invoice/>",
    "xml_sha256": "a" * 64,
    "ubl_json": payload,
    "summary": {},
    "received_at": "2026-08-21T13:55:00.000Z",
    "processed_at": None,
    "last_error": None,
    **columns,
  }
  casts = {
    "issue_date": "date",
    "due_date": "date",
    "ubl_json": "jsonb",
    "summary": "jsonb",
    "received_at": "timestamptz",
    "processed_at": "timestamptz",
    "created_at": "timestamptz",
    "company_id": "uuid",
    "inbox_item_id": "uuid",
    "xml_document_id": "uuid",
  }
  bound = {k: (js_stringify(v) if casts.get(k) == "jsonb" else (str(v) if isinstance(v, UUID) else v)) for k, v in values.items()}
  names = ", ".join(values)
  params = ", ".join(f"CAST(CAST(:{k} AS text) AS {casts[k]})" if k in casts else f":{k}" for k in values)
  row = (await session.execute(text(f"INSERT INTO peppol_inbound_documents ({names}) VALUES ({params}) RETURNING *"), bound)).mappings().one()
  return pg_row(row)


async def inbound_row(session: AsyncSession, row_id: str) -> dict[str, Any]:
  return pg_row((await session.execute(text("SELECT * FROM peppol_inbound_documents WHERE id = CAST(:id AS uuid)"), {"id": row_id})).mappings().one())


async def inbound_by_document(session: AsyncSession, provider_document_id: str) -> dict[str, Any] | None:
  row = (await session.execute(text("SELECT * FROM peppol_inbound_documents WHERE provider_document_id = :d"), {"d": provider_document_id})).mappings().first()
  return pg_row(row) if row is not None else None


async def insert_inbox_item(session: AsyncSession, company: UUID, user_id: UUID) -> str:
  item_id = (
    await session.execute(
      text("INSERT INTO invoice_inbox_items (company_id, user_id, source, status) VALUES (:c, :u, 'peppol', 'received') RETURNING id"),
      {"c": company, "u": user_id},
    )
  ).scalar_one()
  return str(item_id)


async def refuse_statement(session: AsyncSession, table: str, *, when: str, condition: str, sqlstate: str, message: str) -> None:
  """A statement on `table` the database refuses with `sqlstate` (the TS's queued `{ error: { code, message } }`) for
  the rows `condition` (plpgsql over NEW) selects, for the rest of the test (its transaction is rolled back)."""
  name = f"refuse_{uuid4().hex[:8]}"
  quoted = message.replace("'", "''")
  await session.execute(
    text(f"""CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
             BEGIN IF {condition} THEN RAISE EXCEPTION '{quoted}' USING ERRCODE = '{sqlstate}'; END IF; RETURN NEW; END $$""")
  )
  await session.execute(text(f"CREATE TRIGGER {name} BEFORE {when} ON {table} FOR EACH ROW EXECUTE FUNCTION {name}()"))


async def registration_rows(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(text("SELECT * FROM peppol_registrations WHERE company_id = :c ORDER BY created_at, id"), {"c": company})
  return [dict(r) for r in rows.mappings().all()]
