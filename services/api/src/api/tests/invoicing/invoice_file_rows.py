"""Rows shared by the suites over an invoice's sent copies and linked files (invoicing.api.15)."""

import hashlib
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import service as bookkeeping
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

SENT_AT = datetime(2026, 10, 1, 8, 0, tzinfo=UTC)


class Archive:
  """The document storage: the bytes at each path (downloadDocumentObject). A path without bytes cannot be read."""

  def __init__(self) -> None:
    self.files: dict[str, bytes] = {}
    self.reads: list[str] = []

  async def download(self, storage_path: str, _company_id: Any) -> Any:
    self.reads.append(storage_path)
    data = self.files.get(storage_path)
    return SimpleNamespace(data=data, error=None if data is not None else "not found", resolved_path=storage_path)


@pytest.fixture
def archive(monkeypatch: pytest.MonkeyPatch) -> Archive:
  fake = Archive()
  monkeypatch.setattr(bookkeeping, "download_document_object", fake.download)
  return fake


async def insert_file(
  session: AsyncSession,
  company_id: UUID,
  user_id: UUID,
  file_name: str = "tidrapport.pdf",
  *,
  archive: Archive | None = None,
  content: bytes = b"%PDF-1.7",
  size: int | None = None,
  mime_type: str = "application/pdf",
  current: bool = True,
  journal_entry_id: UUID | None = None,
) -> UUID:
  """A document of the archive, with its bytes in `archive` when given."""
  document_id = uuid4()
  path = f"documents/{company_id}/{document_id}"
  await session.execute(
    text("""
      INSERT INTO document_attachments (id, user_id, company_id, storage_path, file_name, sha256_hash, file_size_bytes, mime_type, is_current_version,
                                        journal_entry_id)
      VALUES (:id, :u, :c, :path, :name, :sha, :size, :mime, :current, :je)
    """),
    {
      "id": document_id,
      "u": user_id,
      "c": company_id,
      "path": path,
      "name": file_name,
      "sha": hashlib.sha256(content).hexdigest(),
      "size": len(content) if size is None else size,
      "mime": mime_type,
      "current": current,
      "je": journal_entry_id,
    },
  )
  if archive is not None:
    archive.files[path] = content
  return document_id


async def insert_delivery(
  session: AsyncSession,
  company_id: UUID,
  user_id: UUID,
  invoice_id: UUID,
  document_id: UUID | None = None,
  *,
  status: str = "sent",
  filename: str = "Faktura-2026-0042.pdf",
  sent_at: datetime = SENT_AT,
) -> UUID:
  """One delivery of the invoice: an email that kept `document_id`, or (status 'marked_sent') a manual mark."""
  delivery_id = uuid4()
  email = status != "marked_sent"
  await session.execute(
    text("""
      INSERT INTO invoice_deliveries (id, company_id, user_id, invoice_id, channel, status, to_addresses, subject, body_text, body_html, provider,
                                      document_attachment_id, attachment_filename, attachment_content_type, attachment_sha256, sent_at, created_at)
      VALUES (:id, :c, :u, :i, :channel, :status, CAST(:to AS text[]), :subject, :body, :html, :provider, :d, :name, :type, :sha, :sent, :created)
    """),
    {
      "id": delivery_id,
      "c": company_id,
      "u": user_id,
      "i": invoice_id,
      "channel": "email" if email else "manual",
      "status": status,
      "to": ["kund@test.se"] if email else [],
      "subject": "Faktura" if email else None,
      "body": "Hej" if email else None,
      "html": "<p>Hej</p>" if email else None,
      "provider": "resend" if email else None,
      "d": document_id,
      "name": filename if document_id else None,
      "type": "application/pdf" if document_id else None,
      "sha": "c" * 64 if document_id else None,
      "sent": sent_at if status in ("sent", "marked_sent") else None,
      "created": sent_at,
    },
  )
  return delivery_id


async def link(session: AsyncSession, table: str, company_id: UUID, invoice_id: UUID, document_id: UUID) -> None:
  await session.execute(
    text(f"INSERT INTO {table} (company_id, invoice_id, document_id, created_at) VALUES (:c, :i, :d, clock_timestamp())"),
    {"c": company_id, "i": invoice_id, "d": document_id},
  )


async def linked(session: AsyncSession, table: str, invoice_id: UUID) -> list[UUID]:
  return list((await session.execute(text(f"SELECT document_id FROM {table} WHERE invoice_id = :i ORDER BY created_at, id"), {"i": invoice_id})).scalars())
