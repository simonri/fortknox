"""What the chat takes in: every document the pipe can read, photos and PDFs and the office types (port of
src/extensions/general/whatsapp-inbox/lib/chat-mime.ts). HEIC never arrives (WhatsApp transcodes photos to JPEG); audio, video and the
rest get the M15 nudge. The worker (the M15 rejection) and the webhook (the instant checkmark) both gate on it."""

from typing import Final

from api.common.zod import js_trim
from api.documents.read.types import IMAGE_MIME_TYPES, OFFICE_MIME_TYPES

CHAT_ALLOWED_MIME_TYPES: Final[frozenset[str]] = frozenset({"application/pdf", *IMAGE_MIME_TYPES, *OFFICE_MIME_TYPES, "text/plain"})


def normalize_chat_mime(mime: str | None) -> str:
  """A raw MIME header value as the allowlist stores it."""
  return js_trim((mime or "").split(";")[0]).lower()
