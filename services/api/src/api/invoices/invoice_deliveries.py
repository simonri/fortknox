"""The tracked invoice email and the imported original (port of src/lib/invoices/invoice-deliveries.ts;
recordManualInvoiceDelivery lives in issue_and_book.py).

The service-only RPCs reserve_invoice_delivery, capture_invoice_delivery_payload, finalize_invoice_delivery and
record_imported_invoice_delivery are ported in here (db_objects python_service). Each re-authorizes the actor as a writable member of the company
(authorize_invoice_delivery_service_actor) and binds every transition to the reserved invoice; the
enforce_invoice_delivery_immutability trigger stays the backstop for the row's lifecycle.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import document_service
from api.bookkeeping.rows import pg_error_message
from api.invoices.issue_and_book import InvoiceDeliverySnapshotError
from api.mailer.brand_sender import get_sender_for_company
from api.mailer.service import EmailAttachment, EmailService, SendEmailOptions

PDF_CONTENT_TYPE = "application/pdf"


class _RpcRefusal(Exception):
  """A RAISE inside one of the ported RPCs: its message, as PostgREST's error.message carried it."""


@dataclass(slots=True)
class TrackedInvoiceEmailResult:
  success: bool
  delivery_id: str
  document_id: str
  provider: str | None = None
  message_id: str | None = None
  error: str | None = None
  tracking_warning: Literal["finalize_failed", "failure_record_failed", "failure_cleanup_failed"] | None = None


@dataclass(frozen=True, slots=True)
class ArchivedDocument:
  """The archived PDF an earlier delivery sent."""

  id: str
  sha256_hash: str


def _addresses(value: str | list[str] | None) -> list[str]:
  if not value:
    return []
  return value if isinstance(value, list) else [value]


async def _authorize_actor(session: AsyncSession, company_id: Any, actor_user_id: Any) -> str:
  """authorize_invoice_delivery_service_actor: the actor must be an owner/admin/member of the company."""
  allowed = (
    await session.execute(
      text("""
        SELECT EXISTS (SELECT 1 FROM company_members cm WHERE cm.company_id = CAST(:c AS uuid)
          AND cm.user_id = CAST(:u AS uuid) AND cm.role IN ('owner', 'admin', 'member'))
      """),
      {"c": str(company_id), "u": str(actor_user_id) if actor_user_id is not None else None},
    )
  ).scalar_one()
  if actor_user_id is None or not allowed:
    raise _RpcRefusal("invoice delivery actor is not a writable company member")
  return str(actor_user_id)


async def _reserve_rpc(session: AsyncSession, company_id: Any, invoice_id: Any, actor_user_id: Any) -> str:
  actor_id = await _authorize_actor(session, company_id, actor_user_id)
  exists = (
    await session.execute(
      text("SELECT EXISTS (SELECT 1 FROM invoices i WHERE i.id = CAST(:i AS uuid) AND i.company_id = CAST(:c AS uuid))"),
      {"i": str(invoice_id), "c": str(company_id)},
    )
  ).scalar_one()
  if not exists:
    raise _RpcRefusal("invoice not found for delivery reservation")
  while True:
    try:
      async with session.begin_nested():
        return str(
          (
            await session.execute(
              text("""
                INSERT INTO invoice_deliveries (company_id, user_id, invoice_id, channel, status)
                VALUES (CAST(:c AS uuid), CAST(:u AS uuid), CAST(:i AS uuid), 'email', 'preparing') RETURNING id
              """),
              {"c": str(company_id), "u": actor_id, "i": str(invoice_id)},
            )
          ).scalar_one()
        )
    except DBAPIError as e:
      if getattr(e.orig, "sqlstate", None) != "23505":
        raise
    existing = (
      await session.execute(
        text("""
          SELECT d.id, d.user_id, d.created_at > now() - interval '15 minutes' AS fresh FROM invoice_deliveries d
           WHERE d.company_id = CAST(:c AS uuid) AND d.invoice_id = CAST(:i AS uuid) AND d.status = 'preparing' FOR UPDATE
        """),
        {"c": str(company_id), "i": str(invoice_id)},
      )
    ).first()
    if existing is None:
      continue
    if str(existing.user_id) == actor_id:
      return str(existing.id)
    if existing.fresh:
      raise _RpcRefusal("invoice delivery is already being prepared")
    await session.execute(text("DELETE FROM invoice_deliveries WHERE id = :id"), {"id": existing.id})


async def reserve_invoice_delivery(session: AsyncSession, *, company_id: Any, user_id: Any, invoice_id: Any) -> str:
  """Persist a reusable delivery attempt before allocating an invoice number. The unique preparing row is also the
  concurrency lock for one invoice send."""
  try:
    async with session.begin_nested():
      return await _reserve_rpc(session, company_id, invoice_id, user_id)
  except _RpcRefusal as e:
    raise InvoiceDeliverySnapshotError(f"Failed to reserve invoice delivery: {e}") from e
  except DBAPIError as e:
    raise InvoiceDeliverySnapshotError(f"Failed to reserve invoice delivery: {pg_error_message(e) or 'unknown error'}") from e


async def _capture_rpc(session: AsyncSession, values: Mapping[str, Any]) -> str:
  actor_id = await _authorize_actor(session, values["company_id"], values["actor_user_id"])
  captured = (
    await session.execute(
      text("""
        UPDATE invoice_deliveries
           SET status = 'pending', to_addresses = :to, cc_addresses = :cc, bcc_addresses = :bcc, reply_to = :reply_to,
               from_name = :from_name, subject = :subject, body_text = :body_text, body_html = :body_html,
               document_attachment_id = CAST(:document_id AS uuid), attachment_filename = :filename,
               attachment_content_type = :content_type, attachment_sha256 = :sha256
         WHERE id = CAST(:delivery_id AS uuid) AND company_id = CAST(:company_id AS uuid) AND invoice_id = CAST(:invoice_id AS uuid)
           AND user_id = CAST(:actor AS uuid) AND status = 'preparing'
        RETURNING id
      """),
      {**values, "actor": actor_id},
    )
  ).scalar_one_or_none()
  if captured is None:
    raise _RpcRefusal("invoice delivery reservation cannot capture payload")
  return str(captured)


async def _finalize_rpc(
  session: AsyncSession,
  *,
  delivery_id: str,
  company_id: Any,
  actor_user_id: Any,
  status: str,
  provider: str | None,
  message_id: str | None,
  error_code: str | None,
) -> str:
  actor_id = await _authorize_actor(session, company_id, actor_user_id)
  if status == "sent":
    sql = """
      UPDATE invoice_deliveries SET status = 'sent', provider = :provider, provider_message_id = :message_id, error_code = NULL,
             sent_at = now(), failed_at = NULL
       WHERE id = CAST(:d AS uuid) AND company_id = CAST(:c AS uuid) AND user_id = CAST(:u AS uuid) AND status = 'pending' RETURNING id
    """
  elif status == "failed":
    sql = """
      UPDATE invoice_deliveries SET status = 'failed', provider = :provider, provider_message_id = NULL,
             error_code = COALESCE(:error_code, 'provider_failed'), document_attachment_id = NULL, sent_at = NULL, failed_at = now()
       WHERE id = CAST(:d AS uuid) AND company_id = CAST(:c AS uuid) AND user_id = CAST(:u AS uuid) AND status = 'pending' RETURNING id
    """
  else:
    raise _RpcRefusal("invoice delivery terminal status must be sent or failed")
  finalized = (
    await session.execute(
      text(sql), {"provider": provider, "message_id": message_id, "error_code": error_code, "d": delivery_id, "c": str(company_id), "u": actor_id}
    )
  ).scalar_one_or_none()
  if finalized is None:
    raise _RpcRefusal("invoice delivery cannot be finalized")
  return str(finalized)


async def _try_finalize(session: AsyncSession, **kwargs: Any) -> str | None:
  try:
    async with session.begin_nested():
      return await _finalize_rpc(session, **kwargs)
  except (_RpcRefusal, DBAPIError):
    return None


async def send_tracked_invoice_email(
  session: AsyncSession,
  *,
  email_service: EmailService,
  company_id: Any,
  user_id: Any,
  invoice_id: Any,
  delivery_id: str,
  to: str | list[str],
  cc: str | list[str] | None = None,
  bcc: str | list[str] | None = None,
  reply_to: str | None = None,
  from_name: str | None = None,
  from_: Any = None,
  subject: str,
  html: str,
  text_body: str,
  filename: str,
  pdf_buffer: bytes,
  extra_attachments: Sequence[EmailAttachment] = (),
  archived_document: ArchivedDocument | None = None,
) -> TrackedInvoiceEmailResult:
  """Archive the PDF, capture the delivery snapshot, send, and record the terminal state. A snapshot that cannot be
  persisted blocks the send (InvoiceDeliverySnapshotError). `extra_attachments` are the invoice's own attachments
  (invoice_attachments.py), emailed after the PDF in this order with their original file names.
  `archived_document`: the archive already holds `pdf_buffer`, a resend of the file an earlier delivery archived
  (crm#1339); the delivery then points at that document instead of archiving a copy, and a failed send never deletes
  it: it belongs to the delivery that archived it."""
  if archived_document is not None:
    document_id, sha256_hash = archived_document.id, archived_document.sha256_hash
  else:
    document = await document_service.upload_document(
      session, user_id, company_id, {"name": filename, "buffer": pdf_buffer, "type": PDF_CONTENT_TYPE}, {"upload_source": "system"}
    )
    document_id, sha256_hash = str(document["id"]), document.get("sha256_hash")
  owns_document = archived_document is None

  capture_error: str | None = None
  captured_id: str | None = None
  try:
    async with session.begin_nested():
      captured_id = await _capture_rpc(
        session,
        {
          "delivery_id": delivery_id,
          "company_id": str(company_id),
          "invoice_id": str(invoice_id),
          "actor_user_id": user_id,
          "to": _addresses(to),
          "cc": _addresses(cc),
          "bcc": _addresses(bcc),
          "reply_to": reply_to or None,
          "from_name": from_name or None,
          "subject": subject,
          "body_text": text_body,
          "body_html": html,
          "document_id": document_id,
          "filename": filename,
          "content_type": PDF_CONTENT_TYPE,
          "sha256": sha256_hash,
        },
      )
  except _RpcRefusal as e:
    capture_error = str(e)
  except DBAPIError as e:
    capture_error = pg_error_message(e)
  if capture_error is not None or captured_id != delivery_id:
    if owns_document:
      try:
        await document_service.delete_document(session, company_id, document_id)
      except Exception:
        pass
    raise InvoiceDeliverySnapshotError(f"Failed to persist invoice delivery snapshot: {capture_error or 'unknown error'}")

  # Brand mail: the company stays the displayed sender but rides the brand's verified sender domain when it has one.
  brand_sender = await get_sender_for_company(company_id)
  result = await email_service.send_email(
    SendEmailOptions(
      to=to,
      cc=cc,
      bcc=bcc,
      subject=subject,
      html=html,
      text=text_body,
      reply_to=reply_to,
      from_name=from_name,
      from_address=brand_sender.from_address or None,
      from_=from_,
      attachments=[EmailAttachment(filename=filename, content=pdf_buffer, content_type=PDF_CONTENT_TYPE), *extra_attachments],
    )
  )

  if not result.success:
    failed_id = await _try_finalize(
      session,
      delivery_id=delivery_id,
      company_id=company_id,
      actor_user_id=user_id,
      status="failed",
      provider=result.provider or None,
      message_id=None,
      error_code="provider_failed",
    )
    failure_recorded = failed_id == delivery_id
    cleanup_failed = False
    if failure_recorded and owns_document:
      try:
        cleanup = await document_service.delete_document(session, company_id, document_id)
        cleanup_failed = not cleanup.get("ok")
      except Exception:
        cleanup_failed = True
    warning: Any = None if failure_recorded and not cleanup_failed else ("failure_record_failed" if not failure_recorded else "failure_cleanup_failed")
    return TrackedInvoiceEmailResult(
      success=False,
      provider=result.provider,
      message_id=result.message_id,
      error=result.error,
      delivery_id=delivery_id,
      document_id=document_id,
      tracking_warning=warning,
    )

  finalized_id = await _try_finalize(
    session,
    delivery_id=delivery_id,
    company_id=company_id,
    actor_user_id=user_id,
    status="sent",
    provider=result.provider or None,
    message_id=result.message_id or None,
    error_code=None,
  )
  return TrackedInvoiceEmailResult(
    success=True,
    provider=result.provider,
    message_id=result.message_id,
    error=result.error,
    delivery_id=delivery_id,
    document_id=document_id,
    tracking_warning=None if finalized_id == delivery_id else "finalize_failed",
  )


async def _record_imported_rpc(
  session: AsyncSession, *, company_id: Any, invoice_id: Any, actor_user_id: Any, provider: str, provider_message_id: str, document_id: Any
) -> str | None:
  actor_id = await _authorize_actor(session, company_id, actor_user_id)
  if not (provider or "").strip(" ") or not (provider_message_id or "").strip(" "):
    raise _RpcRefusal("imported invoice delivery needs its provider reference")
  company = str(company_id)
  invoice = await session.execute(
    text("SELECT 1 FROM invoices i WHERE i.id = CAST(:i AS uuid) AND i.company_id = CAST(:c AS uuid)"), {"i": str(invoice_id), "c": company}
  )
  if invoice.first() is None:
    raise _RpcRefusal("invoice not found in company")
  document = (
    await session.execute(
      text("SELECT file_name, mime_type, sha256_hash FROM document_attachments WHERE id = CAST(:d AS uuid) AND company_id = CAST(:c AS uuid)"),
      {"d": str(document_id), "c": company},
    )
  ).first()
  if document is None:
    raise _RpcRefusal("imported invoice document not found in company")
  delivery_id = (
    await session.execute(
      text("""
        INSERT INTO invoice_deliveries (company_id, user_id, invoice_id, channel, status, provider, provider_message_id,
                                        document_attachment_id, attachment_filename, attachment_content_type, attachment_sha256, sent_at)
        VALUES (CAST(:c AS uuid), CAST(:u AS uuid), CAST(:i AS uuid), 'import', 'sent', :provider, :message_id,
                CAST(:d AS uuid), :filename, :content_type, :sha256, now())
        ON CONFLICT (invoice_id) WHERE channel = 'import' DO NOTHING RETURNING id
      """),
      {
        "c": company,
        "u": actor_id,
        "i": str(invoice_id),
        "provider": provider,
        "message_id": provider_message_id,
        "d": str(document_id),
        "filename": document.file_name,
        "content_type": document.mime_type,
        "sha256": document.sha256_hash,
      },
    )
  ).scalar_one_or_none()
  return None if delivery_id is None else str(delivery_id)


async def record_imported_invoice_delivery(
  session: AsyncSession, *, company_id: Any, user_id: Any, invoice_id: Any, provider: str, provider_message_id: str, document_id: Any
) -> str | None:
  """Record the invoice PDF imported from the previous system (Fortnox) as the invoice's archived copy: a delivery with
  channel 'import', no recipients and no message. The evidence columns come from the stored document, and an invoice
  keeps one imported original: the delivery id, or None when it already holds one (another run got there first)."""
  try:
    async with session.begin_nested():
      return await _record_imported_rpc(
        session,
        company_id=company_id,
        invoice_id=invoice_id,
        actor_user_id=user_id,
        provider=provider,
        provider_message_id=provider_message_id,
        document_id=document_id,
      )
  except _RpcRefusal as e:
    raise InvoiceDeliverySnapshotError(f"Failed to persist imported invoice delivery: {e}") from e
  except DBAPIError as e:
    raise InvoiceDeliverySnapshotError(f"Failed to persist imported invoice delivery: {pg_error_message(e) or 'unknown error'}") from e


async def fetch_invoices_with_imported_copy(session: AsyncSession, company_id: Any) -> set[str]:
  """The company's invoices that already hold an imported original, whoever imported it."""
  rows = await session.execute(
    text("SELECT invoice_id::text FROM invoice_deliveries WHERE company_id = CAST(:c AS uuid) AND channel = 'import'"), {"c": str(company_id)}
  )
  return set(rows.scalars())
