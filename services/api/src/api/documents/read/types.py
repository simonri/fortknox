"""Arkiv reading layer (dev_docs/arkiv_plan.md, phase 1): every document gets page text, read locally when a text
layer exists and by the model otherwise (port of src/lib/documents/read/types.ts)."""

from dataclasses import dataclass
from typing import Literal

from api.ai.types import AiTier
from api.documents.upload_types import OFFICE_DOCUMENT_TYPES

type PageReader = Literal["pdf_text", "office", "claude_vision", "text", "html"]


@dataclass(frozen=True, slots=True)
class WordBox:
  """A text run's box in PDF points, top-left origin, page space. `t` is the text as printed."""

  t: str
  x0: float
  y0: float
  x1: float
  y1: float


@dataclass(frozen=True, slots=True)
class ReadPage:
  page_no: int
  text: str
  reader: PageReader
  has_text_layer: bool
  words: list[WordBox] | None = None
  page_width: float | None = None
  page_height: float | None = None


# Why the model did not read every page: never configured, gated for the company, or the pass had a page cap (the
# history lanes).
type ModelSkipReason = Literal["ai_unconfigured", "ai_gated", "budget"]


@dataclass(frozen=True, slots=True)
class ReadOk:
  """`{ok: true, pages, reader, pageCount, partial?}`. `partial` is set when some pages needed the model and it was
  gated or unconfigured: the text pages are stored, the rest waits."""

  pages: list[ReadPage]
  reader: PageReader
  page_count: int
  partial: ModelSkipReason | None = None
  ok: Literal[True] = True


@dataclass(frozen=True, slots=True)
class ReadSkipped:
  """`{ok: false, skipped}`: nothing to read. Structured archives (XML, JSON), unknown binaries, an empty file, or a
  scan whose model is gated or unconfigured."""

  skipped: Literal["structured", "unsupported_mime", "empty", "ai_unconfigured", "ai_gated", "budget"]
  ok: Literal[False] = False


type ReadOutcome = ReadOk | ReadSkipped


@dataclass(frozen=True, slots=True)
class ReadOptions:
  # False for companies outside the Arkiv rollout: text layers are still read, the model is never called.
  allow_model: bool = True
  # Pages the model may transcribe in this pass; None is every page that needs it. Text layers are never capped.
  max_model_pages: int | None = None
  # The model tier that transcribes; the extraction tier when absent. History lanes pass the cheap tier.
  tier: AiTier | None = None


# MIME types the reading layer understands. Kept in one place so the upload allowlist and the router agree.
OFFICE_MIME_TYPES: tuple[str, ...] = OFFICE_DOCUMENT_TYPES
IMAGE_MIME_TYPES: tuple[str, ...] = ("image/jpeg", "image/png", "image/webp", "image/gif", "image/heic", "image/heif")
TEXT_MIME_TYPES: tuple[str, ...] = ("text/plain", "text/html", "application/xhtml+xml")
# Archived as-is, never read into pages: the file IS the structured record.
STRUCTURED_MIME_TYPES: tuple[str, ...] = ("application/xml", "text/xml", "application/json")

# The PostgREST filter that keeps the structured archives (bank responses, XML payloads) out of what Arkiv shows as
# documents: the first rollout company had 468 bank JSON files listed as "unknown type" with a button to say what
# they are. A null mime type stays in. Kept as the TS string; SQL callers use NOT_STRUCTURED_MIME_SQL.
NOT_STRUCTURED_MIME_FILTER = f"mime_type.is.null,mime_type.not.in.({','.join(STRUCTURED_MIME_TYPES)})"
NOT_STRUCTURED_MIME_SQL = "(mime_type IS NULL OR mime_type NOT IN (" + ", ".join(f"'{m}'" for m in STRUCTURED_MIME_TYPES) + "))"


def reader_for_mime(mime_type: str | None) -> PageReader | Literal["structured"] | None:
  if not mime_type:
    return None
  if mime_type == "application/pdf":
    return "pdf_text"
  if mime_type in IMAGE_MIME_TYPES:
    return "claude_vision"
  if mime_type in OFFICE_MIME_TYPES:
    return "office"
  if mime_type in ("text/html", "application/xhtml+xml"):
    return "html"
  if mime_type == "text/plain":
    return "text"
  if mime_type in STRUCTURED_MIME_TYPES:
    return "structured"
  return None


class ReaderUnavailableError(Exception):
  """The reader itself could not be loaded (a native binding the runtime cannot load). That is a fact about the
  environment, never about the document, so nothing is stamped on the document: it stays unread and the backfill
  reads it once the reader is there."""

  def __init__(self, reader: str, cause: object) -> None:
    super().__init__(f"{reader}: {cause}")


READER_UNAVAILABLE = "reader_unavailable"

# Prefix of a stored step failure the AI provider caused (classify_extraction_error says 'provider_unavailable'), so the
# job queue can tell "wait for the provider" from "this document is broken" once the error object is gone.
PROVIDER_UNAVAILABLE = "provider_unavailable"
