"""Rows shared by the two suites over a customer invoice's document links (invoice_attachments, invoice_underlag)."""

from uuid import UUID, uuid4

from api.models.documents import InvoiceAttachment, InvoiceUnderlag
from api.tests.fixtures.pg import Seeded, scalar, seed_company, set_active_company
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

type InvoiceLink = type[InvoiceAttachment] | type[InvoiceUnderlag]


async def seed_member(session: AsyncSession) -> Seeded:
  seeded = await seed_company(session)
  await set_active_company(session, seeded.user_id, seeded.company_id)
  return seeded


async def insert_invoice(session: AsyncSession, s: Seeded, status: str = "draft") -> UUID:
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoices (id, user_id, company_id, invoice_number, invoice_date, due_date, status, currency, total)
      VALUES (:id, :u, :c, :number, '2026-06-01', '2026-07-01', :status, 'SEK', 1250)
    """),
    {"id": invoice_id, "u": s.user_id, "c": s.company_id, "number": None if status == "draft" else f"F-{str(invoice_id)[:8]}", "status": status},
  )
  return invoice_id


async def insert_document(session: AsyncSession, s: Seeded, journal_entry_id: UUID | None = None) -> UUID:
  document_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO document_attachments
        (id, user_id, company_id, storage_path, file_name, sha256_hash, file_size_bytes, mime_type, journal_entry_id)
      VALUES (:id, :u, :c, :path, 'tidrapport.pdf', :sha, 2048, 'application/pdf', :je)
    """),
    {
      "id": document_id,
      "u": s.user_id,
      "c": s.company_id,
      "path": f"{s.company_id}/{document_id}.pdf",
      "sha": document_id.hex.ljust(64, "0"),
      "je": journal_entry_id,
    },
  )
  return document_id


async def link(session: AsyncSession, model: InvoiceLink, company_id: UUID, invoice_id: UUID, document_id: UUID) -> None:
  """The link written with no acting user, as fixtures (and the service role's doors) write it."""
  await session.execute(
    text(f"INSERT INTO {model.__tablename__} (company_id, invoice_id, document_id) VALUES (:c, :i, :d)"),
    {"c": company_id, "i": invoice_id, "d": document_id},
  )


async def add_link(session: AsyncSession, model: InvoiceLink, company_id: UUID, invoice_id: UUID, document_id: UUID) -> None:
  """The link written through the ORM, where the company scope checks the row (PLAN 4.2)."""
  async with session.begin_nested():
    session.add(model(company_id=company_id, invoice_id=invoice_id, document_id=document_id))


async def linked_documents(session: AsyncSession, model: InvoiceLink, invoice_id: UUID) -> list[UUID]:
  """The documents the caller's company scope shows on the invoice."""
  return list((await session.execute(select(model.document_id).where(model.invoice_id == invoice_id))).scalars())


async def remove_links(session: AsyncSession, model: InvoiceLink, invoice_id: UUID) -> int:
  """How many of the invoice's links the caller's company scope lets a DELETE take."""
  removed = await session.execute(delete(model).where(model.invoice_id == invoice_id).execution_options(synchronize_session=False))
  return int(removed.rowcount)  # type: ignore[attr-defined]


async def link_count(session: AsyncSession, model: InvoiceLink, invoice_id: UUID) -> int:
  return int(await scalar(session, f"SELECT count(*) FROM {model.__tablename__} WHERE invoice_id = :i", i=invoice_id))


async def document_exists(session: AsyncSession, document_id: UUID) -> bool:
  return bool(await scalar(session, "SELECT EXISTS (SELECT 1 FROM document_attachments WHERE id = :d)", d=document_id))
