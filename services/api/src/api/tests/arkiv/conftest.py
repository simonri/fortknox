"""Shared fixtures of the arkiv tests: rows in the migrated database (rolled back after the test) where Accounted's tests queued
answers on a Supabase double, and the rollouts read from the settings as in production."""

import json
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.arkiv import service as arkiv
from api.settings import settings
from api.tests.documents.conftest import fake_while_stubbed, tenant
from api.tests.fixtures.pg import Seeded, insert_posted_journal_entry, insert_transaction
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["tenant"]

_TITLES = {
  "agreement.rental": ("Hyresavtal", "landlord_name"),
  "agreement.loan": ("Låneavtal", "lender_name"),
  "minutes.agm": ("Bolagsstämma", "meeting_date"),
  "registration.bolagsverket": ("Registreringsbevis", "company_name"),
}


def _title(*, doc_type: str | None, file_name: str, payload: Any, agreement_title: str | None = None) -> str:
  if agreement_title:
    return agreement_title

  def settled(name: str) -> str | None:
    return ((payload or {}).get(name) or {}).get("normalized")

  if doc_type == "receipt":
    return f"Kvitto {settled('merchant_name')}" if settled("merchant_name") else file_name.rsplit(".", 1)[0]
  if doc_type in _TITLES:
    noun, name = _TITLES[doc_type]
    return f"{noun} {settled(name)}" if settled(name) else noun
  return file_name.rsplit(".", 1)[0]


def _document_date(doc_type: str | None, payload: Any) -> str | None:
  return ((payload or {}).get({"receipt": "receipt_date", "minutes.agm": "meeting_date"}.get(doc_type or "", "signed_on")) or {}).get("normalized")


def _underlag_payload(extracted: Any, doc_type: str | None) -> dict[str, Any]:
  if not extracted:
    return {}
  money = doc_type in (None, "receipt", "supplier_invoice", "credit_note", "customer_invoice")
  invoice = extracted.get("invoice") or {}
  supplier = (extracted.get("supplier") or {}).get("name")
  values = {
    "merchant_name": supplier,
    "supplier_name": supplier,
    "receipt_date": invoice.get("invoiceDate"),
    "total_amount": (extracted.get("totals") or {}).get("total") if money else None,
    "currency": invoice.get("currency") if money else None,
  }
  return {k: {"value": v, "normalized": v} for k, v in values.items() if v is not None}


@pytest.fixture(autouse=True)
def arkiv_seams(monkeypatch: pytest.MonkeyPatch) -> None:
  """Nobody in either rollout unless the test says so; src/lib/arkiv/documents/title.ts for the types these tests read, only
  while it is a stub."""
  monkeypatch.setattr(settings, "ARKIV_COMPANY_IDS", "")
  monkeypatch.setattr(settings, "ARKIV_BRAIN_COMPANY_IDS", "")
  fake_while_stubbed(monkeypatch, arkiv, "document_title", _title)
  fake_while_stubbed(monkeypatch, arkiv, "document_date", _document_date)
  fake_while_stubbed(monkeypatch, arkiv, "underlag_payload", _underlag_payload)


@pytest.fixture
def brain(monkeypatch: pytest.MonkeyPatch, tenant: Seeded) -> Seeded:
  """The tenant, in the brain's rollout."""
  monkeypatch.setattr(settings, "ARKIV_BRAIN_COMPANY_IDS", str(tenant.company_id))
  return tenant


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
  """The product events captured during the test."""
  captured: list[tuple[str, dict[str, Any]]] = []
  monkeypatch.setattr(arkiv, "capture_arkiv_event", lambda name, properties: captured.append((name, properties)))
  return captured


_JSON = ("payload", "validation", "sources", "detail", "value", "old_state", "new_state", "actor", "extracted_data", "channel_context")
_DATES = ("starts_on", "ends_on", "due_on", "due_date", "valid_from", "valid_to")


async def insert(session: AsyncSession, table: str, **columns: Any) -> UUID:
  """A row with these columns (JSON columns as Python values, dates and timestamps as ISO strings); answers its id."""
  row_id = columns.setdefault("event_id" if table == "processing_history" else "id", uuid4())
  casts = {k: "jsonb" if k in _JSON else "date" if k in _DATES else "timestamptz" if k.endswith(("_at", "sys_from", "sys_to")) else None for k in columns}
  values = ", ".join(f"CAST(CAST(:{k} AS text) AS {c})" if c else f":{k}" for k, c in casts.items())
  params = {k: json.dumps(v) if casts[k] == "jsonb" and v is not None else v for k, v in columns.items()}
  await session.execute(text(f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({values})"), params)
  return row_id


async def insert_agreement(session: AsyncSession, tenant: Seeded, document_id: UUID | None, **columns: Any) -> UUID:
  row = {"kind": "rental", "title": "Hyresavtal Vasagatan 12", "company_id": tenant.company_id, "source_document_id": document_id, **columns}
  return await insert(session, "agreements", **row)


async def insert_obligation(session: AsyncSession, tenant: Seeded, agreement_id: UUID, due_on: str, status: str, **columns: Any) -> UUID:
  row = {"kind": "payment", "amount": 12500, "company_id": tenant.company_id, "agreement_id": agreement_id, "due_on": due_on, "status": status, **columns}
  if status == "matched":
    row["transaction_id"] = await insert_transaction(session, tenant.company_id, tenant.user_id)
  return await insert(session, "agreement_obligations", **row)


async def insert_party(session: AsyncSession, tenant: Seeded, display_name: str, **columns: Any) -> UUID:
  return await insert(session, "parties", company_id=tenant.company_id, user_id=tenant.user_id, display_name=display_name, **columns)


async def insert_agreement_deadline(session: AsyncSession, tenant: Seeded, source_key: str, title: str, due_date: str) -> UUID:
  return await insert(
    session,
    "deadlines",
    company_id=tenant.company_id,
    user_id=tenant.user_id,
    title=title,
    due_date=due_date,
    deadline_type="other",
    source="system",
    source_key=source_key,
  )


async def insert_fact(session: AsyncSession, tenant: Seeded, predicate: str, value_text: str, **columns: Any) -> UUID:
  row = {
    "company_id": tenant.company_id,
    "subject_kind": "company",
    "subject_id": tenant.company_id,
    "predicate": predicate,
    "value": value_text,
    "value_text": value_text,
    "source_kind": "extraction",
    **columns,
  }
  return await insert(session, "company_facts", **row)


async def insert_activity(session: AsyncSession, tenant: Seeded, document_id: UUID, kind: str = "extract", at: str = "2026-09-15T10:00:00Z") -> UUID:
  agent = await insert(session, "agents", kind="software", name=f"arkiv.{kind}.{uuid4()}", version="1")
  return await insert(
    session,
    "activities",
    company_id=tenant.company_id,
    document_id=document_id,
    agent_id=agent,
    kind=kind,
    started_at=at,
    ended_at=at,
    outcome="settled",
  )


async def insert_extraction(session: AsyncSession, tenant: Seeded, document_id: UUID, schema_type: str, payload: dict[str, Any], **columns: Any) -> UUID:
  await session.execute(
    text("INSERT INTO extraction_schemas (schema_type, version, json_schema, field_kinds) VALUES (:t, 1, '{}', '{}') ON CONFLICT DO NOTHING"),
    {"t": schema_type},
  )
  row = {
    "company_id": tenant.company_id,
    "document_id": document_id,
    "activity_id": await insert_activity(session, tenant, document_id),
    "schema_type": schema_type,
    "schema_version": 1,
    "pass": "consensus",
    "payload": payload,
    **columns,
  }
  return await insert(session, "document_extractions", **row)


async def post_entry(session: AsyncSession, tenant: Seeded, voucher_number: int, entry_date: date = date(2026, 6, 1)) -> UUID:
  return await insert_posted_journal_entry(session, tenant, voucher_number=voucher_number, entry_date=entry_date)


async def break_table(session: AsyncSession, table: str) -> None:
  """The next read of `table` fails in the database (rolled back with the test)."""
  await session.execute(text(f"ALTER TABLE {table} RENAME TO {table}_gone"))
