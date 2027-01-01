"""Support attachment rules (port of src/lib/support/attachments.ts), applied by POST /support/contact. The dialog reads
the same rules from apps/web/src/lib/support/attachments.ts, so the client never offers to send something the server
will reject.

Attachments ride along on the existing support email. This module only defines the transport limits and does not add a
storage path.
"""

import re

from api.common.zod import js_trim

# What a support reader can actually open without extra tooling.
SUPPORT_ATTACHMENT_TYPES: tuple[str, ...] = ("image/jpeg", "image/png", "image/webp", "application/pdf")

_EXTENSIONS: dict[str, str] = {
  "image/jpeg": ".jpg",
  "image/png": ".png",
  "image/webp": ".webp",
  "application/pdf": ".pdf",
}

SUPPORT_MAX_ATTACHMENTS = 5

# Total bytes across all attachments in one message. Accounted sized it under its host's 4.5 MB request-body ceiling;
# a support mailbox is not a file transfer service, so the cap applies everywhere.
SUPPORT_MAX_ATTACHMENT_TOTAL_MB = 4
SUPPORT_MAX_ATTACHMENT_TOTAL_BYTES = SUPPORT_MAX_ATTACHMENT_TOTAL_MB * 1024 * 1024

# The `accept` attribute for the file picker.
SUPPORT_ATTACHMENT_ACCEPT = ",".join(SUPPORT_ATTACHMENT_TYPES)


def is_supported_attachment_type(type_: str | None) -> bool:
  return (type_ or "").lower() in SUPPORT_ATTACHMENT_TYPES


def _units(value: str) -> bytes:
  return value.encode("utf-16-le", "surrogatepass")


def _text(units: bytes) -> str:
  """JS slices count UTF-16 code units. A cut inside a surrogate pair leaves half a character, which a mail header
  cannot carry: it becomes U+FFFD, as it did when Accounted's request body was encoded."""
  return units.decode("utf-16-le", "replace")


def sanitize_attachment_filename(raw: str | None) -> str:
  """A client-supplied name made safe for a mail header: no path separators, no control characters, bounded length. The
  extension is kept when there is one so the attachment still opens with the right app."""
  last = re.split(r"[\\/]", raw or "")[-1]
  base = js_trim("".join(ch for ch in last if ord(ch) >= 0x20 and ord(ch) != 0x7F))
  if not base:
    return "bilaga"
  units = _units(base)
  if len(units) // 2 > 100:
    return f"{_text(units[: 80 * 2])}-{_text(units[-16 * 2 :])}"
  return base


def support_attachment_filename(raw: str | None, type_: str) -> str:
  """The mail attachment's name with an extension that agrees with the verified MIME type. A browser-supplied name must
  not make a PDF look executable."""
  safe = sanitize_attachment_filename(raw)
  extension = _EXTENSIONS.get(type_.lower(), ".bin")
  last_dot = safe.rfind(".")
  stem = (safe[:last_dot] if last_dot > 0 else safe) or "bilaga"
  return f"{_text(_units(stem)[: (100 - len(extension)) * 2])}{extension}"
