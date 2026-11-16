"""Shared fixtures for the documents tests.

Accounted's tests drove the documents code over Supabase doubles. Here rows go into the migrated database through
the test's session (rolled back after the test). The owners of what these routes and services call are not all
ported yet (arkiv's flags and stores, bookkeeping's document service); `ArkivFake` stands in for arkiv's stubs with
the TS behavior, and only while they still raise PortStub, so the tests run the real code once arkiv lands.
"""

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.arkiv import service as arkiv
from api.common.port_stub import PortStub
from api.tests.fixtures.pg import Seeded, insert_company, insert_company_member, insert_fiscal_period, insert_user
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def fake_while_stubbed(monkeypatch: pytest.MonkeyPatch, module: Any, name: str, fake: Any, *probe: Any) -> None:
  """Replace `module.name` with `fake` only while it is still a PortStub (calling it with `probe` raises PortStub):
  once the owner module ports it, the test runs the real code with no edit. An async stub is replaced outright (an
  unawaited coroutine cannot be probed) while its body is still the stub."""
  import inspect

  target = getattr(module, name)
  if inspect.iscoroutinefunction(target):
    if "PortStub(" in inspect.getsource(target):
      monkeypatch.setattr(module, name, fake)
    return
  try:
    target(*probe)
  except PortStub:
    monkeypatch.setattr(module, name, fake)


@dataclass
class ArkivFake:
  """arkiv's flag (src/lib/arkiv/flag.ts) and the side effects the documents code calls, as the TS tests mocked them."""

  brain: bool = False
  shelf: bool = True
  stale_marked: list[str] = field(default_factory=list)
  events: list[tuple[str, dict[str, Any]]] = field(default_factory=list)


@pytest.fixture(autouse=True)
def arkiv_fake(monkeypatch: pytest.MonkeyPatch) -> ArkivFake:
  fake = ArkivFake()

  async def mark_company_graph_stale(_session: AsyncSession, company_id: str) -> None:
    fake.stale_marked.append(company_id)

  def capture_arkiv_event(name: str, properties: dict[str, Any]) -> None:
    fake.events.append((name, properties))

  fake_while_stubbed(monkeypatch, arkiv, "is_arkiv_enabled", lambda company_id: fake.shelf and bool(company_id), "c")
  fake_while_stubbed(monkeypatch, arkiv, "is_arkiv_brain_enabled", lambda company_id: fake.brain and bool(company_id), "c")
  fake_while_stubbed(monkeypatch, arkiv, "mark_company_graph_stale", mark_company_graph_stale)
  fake_while_stubbed(monkeypatch, arkiv, "capture_arkiv_event", capture_arkiv_event, "e", {})
  return fake


async def seed(session: AsyncSession, *, is_closed: bool = False, name: str = "Exempelbolaget AB", org_number: str | None = "559000-0000") -> Seeded:
  """A user, their company (owner) and its 2026 fiscal period."""
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id, name=name)
  if org_number is not None:
    await session.execute(text("UPDATE companies SET org_number = :o WHERE id = :c"), {"o": org_number, "c": company_id})
  await insert_company_member(session, company_id, user_id, "owner")
  return Seeded(user_id, company_id, await insert_fiscal_period(session, user_id, company_id, is_closed=is_closed))


@pytest_asyncio.fixture
async def seeded(session: AsyncSession) -> Seeded:
  return await seed(session)


def sha256_hex(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


async def insert_doc(session: AsyncSession, seeded: Seeded, **columns: Any) -> UUID:
  """A document_attachments row with Accounted's test defaults; `columns` override or add any column."""
  document_id = columns.pop("id", None) or uuid4()
  row: dict[str, Any] = {
    "id": document_id,
    "user_id": seeded.user_id,
    "company_id": seeded.company_id,
    "storage_path": f"documents/{seeded.company_id}/{document_id}.pdf",
    "file_name": "hyresavtal.pdf",
    "file_size_bytes": 1024,
    "mime_type": "application/pdf",
    "sha256_hash": hashlib.sha256(str(document_id).encode()).hexdigest(),
    **columns,
  }
  for key, value in list(row.items()):
    if isinstance(value, dict | list) and key in ("extracted_data",):
      row[key] = json.dumps(value)
  names = ", ".join(row)
  values = ", ".join(_cast(k) for k in row)
  await session.execute(text(f"INSERT INTO document_attachments ({names}) VALUES ({values})"), row)
  return document_id


_TIMESTAMPS = ("pages_read_at", "extracted_at", "admitted_at", "created_at", "digitization_date", "fields_extracted_at", "updated_at")


def _cast(key: str) -> str:
  if key == "extracted_data":
    return f"CAST(:{key} AS jsonb)"
  if key in _TIMESTAMPS:
    return f"CAST(CAST(:{key} AS text) AS timestamptz)"
  return f":{key}"


async def insert_page(
  session: AsyncSession, seeded: Seeded, document_id: UUID, page_no: int, page_text: str, *, reader: str = "pdf_text", has_text_layer: bool = True
) -> None:
  await session.execute(
    text("""
      INSERT INTO document_pages (company_id, document_id, page_no, text, reader, has_text_layer)
      VALUES (:c, :d, :n, :t, :r, :h)
    """),
    {"c": seeded.company_id, "d": document_id, "n": page_no, "t": page_text, "r": reader, "h": has_text_layer},
  )


async def insert_classification(
  session: AsyncSession,
  seeded: Seeded,
  document_id: UUID,
  *,
  doc_type: str = "receipt",
  decided_by: str = "model",
  is_current: bool = True,
  rules_version: str | None = None,
  created_at: datetime | str | None = None,
  **columns: Any,
) -> UUID:
  classification_id = uuid4()
  row: dict[str, Any] = {
    "id": classification_id,
    "company_id": seeded.company_id,
    "document_id": document_id,
    "doc_type": doc_type,
    "confidence": 0.9,
    "relevance": "relevant",
    "decided_by": decided_by,
    "is_current": is_current,
    "rules_version": rules_version,
    **columns,
  }
  if created_at is not None:
    row["created_at"] = created_at
  names = ", ".join(row)
  values = ", ".join(f"CAST(CAST(:{k} AS text) AS timestamptz)" if k == "created_at" else f":{k}" for k in row)
  await session.execute(text(f"INSERT INTO document_classifications ({names}) VALUES ({values})"), row)
  return classification_id


async def row(session: AsyncSession, sql: str, **params: Any) -> dict[str, Any] | None:
  found = (await session.execute(text(sql), params)).mappings().first()
  return dict(found) if found is not None else None


async def rows(session: AsyncSession, sql: str, **params: Any) -> list[dict[str, Any]]:
  return [dict(r) for r in (await session.execute(text(sql), params)).mappings().all()]
