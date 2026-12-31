"""The in-app support form's mail (the body of src/app/api/support/contact/route.ts): what may be sent, and the mail."""

from collections.abc import Sequence
from typing import Any

from starlette.datastructures import UploadFile

from api.bookkeeping.service import validate_document_magic_bytes
from api.common.error_messages import get_error_message
from api.common.support import get_support_recipient_email
from api.common.zod import js_length, js_trim
from api.companies.branding_config import get_branding
from api.mailer.service import EmailAttachment, SendEmailOptions, get_email_service
from api.workspace.support_attachments import (
  SUPPORT_MAX_ATTACHMENT_TOTAL_BYTES,
  SUPPORT_MAX_ATTACHMENT_TOTAL_MB,
  SUPPORT_MAX_ATTACHMENTS,
  is_supported_attachment_type,
  support_attachment_filename,
)

DEFAULT_SUBJECT = "Supportärende"

_UNSAFE_PDF_PREFIXES = (
  b"MZ",  # Windows executable
  b"\x7fELF",
  b"PK\x03\x04",  # ZIP container
  b"#!",  # executable script
)


class SupportRefusal(Exception):
  """A message that was not sent, with the Swedish text and the status the route answers."""

  def __init__(self, message: Any, status_code: int = 400) -> None:
    super().__init__(message)
    self.message = message
    self.status_code = status_code


def _escape_html(value: str) -> str:
  return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _trimmed(value: Any) -> str:
  """`value?.trim()`, '' for an absent value: a JSON number or object throws (a 500), as it did."""
  if value is None:
    return ""
  if not isinstance(value, str):
    raise TypeError("value?.trim is not a function")
  return js_trim(value)


def validated_message(raw: Any) -> str:
  message = _trimmed(raw)
  if js_length(message) < 5:
    raise SupportRefusal("Meddelandet måste vara minst 5 tecken")
  if js_length(message) > 5000:
    raise SupportRefusal("Meddelandet får vara max 5000 tecken")
  return message


def _refuse_attachment(message: str) -> SupportRefusal:
  return SupportRefusal(get_error_message(message, status_code=400))


async def parse_support_attachments(files: Sequence[UploadFile]) -> list[EmailAttachment]:
  """Attachments are relayed through the existing email service. Their bytes are checked against the declared type
  instead of trusting multipart headers."""
  if len(files) > SUPPORT_MAX_ATTACHMENTS:
    raise _refuse_attachment(f"Du kan bifoga max {SUPPORT_MAX_ATTACHMENTS} filer")

  attachments: list[EmailAttachment] = []
  total_bytes = 0
  for file in files:
    file_type = (file.content_type or "").lower()
    if not is_supported_attachment_type(file_type):
      raise _refuse_attachment("Bifogade filer måste vara bilder (JPG, PNG, WEBP) eller PDF")

    content = await file.read()
    total_bytes += len(content)
    if total_bytes > SUPPORT_MAX_ATTACHMENT_TOTAL_BYTES:
      raise _refuse_attachment(f"Bilagorna får väga max {SUPPORT_MAX_ATTACHMENT_TOTAL_MB} MB tillsammans")

    if file_type == "application/pdf" and content.startswith(_UNSAFE_PDF_PREFIXES):
      raise _refuse_attachment("PDF-filen har ett ogiltigt innehåll")
    if magic_error := validate_document_magic_bytes(content, file_type):
      raise _refuse_attachment(magic_error)

    attachments.append(EmailAttachment(filename=support_attachment_filename(file.filename, file_type), content=content, content_type=file_type))
  return attachments


async def send_support_message(*, user_id: str, email: str | None, raw_subject: Any, message: str, files: Sequence[UploadFile]) -> None:
  subject = _trimmed(raw_subject) or DEFAULT_SUBJECT
  attachments = await parse_support_attachments(files)

  email_service = get_email_service()
  if not email_service.is_configured():
    raise SupportRefusal("E-posttjänsten är inte konfigurerad just nu. Försök igen senare.", 503)

  safe_message = _escape_html(message).replace("\n", "<br />")
  # Named in the body as well as attached: a mail client that folds attachments away otherwise hides the fact that they
  # exist at all.
  names = ", ".join(a.filename for a in attachments)
  attachment_html = f"<hr /><p><strong>Bilagor ({len(attachments)}):</strong> {_escape_html(names)}</p>" if attachments else ""
  attachment_text = f"\n\nBilagor ({len(attachments)}): {names}" if attachments else ""

  result = await email_service.send_email(
    SendEmailOptions(
      to=get_support_recipient_email(),
      subject=f"[{get_branding().app_name.lower()} support] {subject}",
      reply_to=email,
      html=f"""
      <p><strong>Från:</strong> {_escape_html(email or "")}</p>
      <p><strong>User ID:</strong> {user_id}</p>
      <p><strong>Ämne:</strong> {_escape_html(subject)}</p>
      <hr />
      <p>{safe_message}</p>
      {attachment_html}
    """,
      text=f"Från: {email or ''}\nUser ID: {user_id}\nÄmne: {subject}\n\n{message}{attachment_text}",
      attachments=attachments,
    )
  )
  if not result.success:
    raise SupportRefusal("Kunde inte skicka meddelandet. Försök igen.", 500)
