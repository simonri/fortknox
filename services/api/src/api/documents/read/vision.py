"""Scans and photos: the model transcribes the page (port of src/lib/documents/read/vision.ts). Plain text out, no
JSON, so nothing to parse and nothing to invent. Page-level provenance only."""

from dataclasses import dataclass
from typing import Literal

from api.ai import get_ai_service
from api.ai.types import AiDocumentInput, AiImageMediaType, AiTier, ExtractFromDocumentRequest, ImageDocument
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.documents.read.types import ReadPage

NO_TEXT = "NO_TEXT"

TRANSCRIBE_SYSTEM = " ".join(
  [
    "You transcribe documents for a Swedish accounting archive. Return the complete text of the page exactly as printed,",
    'in reading order, one line per printed line, tables as rows with cells separated by " | ". Keep numbers, dates,',
    "names and identifiers exactly. Do not summarise, translate, describe, or add anything that is not on the page. If",
    "the page has no printed text to transcribe (blank, unreadable, a photo of an object or a person, a QR code or",
    f"barcode alone), answer with exactly {NO_TEXT} and nothing else.",
  ]
)

# The reader talking about the page instead of transcribing it. Before the NO_TEXT answer the model wrote "The page
# is blank." or described a product photo, and that sentence was stored and searched as if the document said it
# (prod 2026-09-25: 90 pages in 33 companies). Only a short answer in the reader's own voice counts; a real document
# that happens to start "This invoice..." is long and is kept.
COMMENTARY_MAX_CHARS = 400
_COMMENTARY_RE = js_re(
  "|".join(
    [
      r"^\s*(i'm not able",
      "i am not able",
      "i'm unable",
      "i am unable",
      "i cannot",
      "i can't",
      "i do not see",
      "i don't see",
      "(the|this) (page|image|document|photo|picture) (appears|seems|is|contains|does|shows)",
      "there is no (readable |visible |legible )?text",
      "no (readable |visible |legible )?text",
      "unable to (transcribe|read)",
      "jag kan inte",
      "sidan (verkar|är) (vara )?tom",
      "bilden (verkar|innehåller|visar))",
    ]
  ),
  "i",
)


def _utf16_len(s: str) -> int:
  return len(s.encode("utf-16-le", "surrogatepass")) // 2


def is_reader_commentary(text: str) -> bool:
  t = js_trim(text)
  if t in ("", NO_TEXT):
    return True
  return _utf16_len(t) < COMMENTARY_MAX_CHARS and _COMMENTARY_RE.search(t) is not None


@dataclass(frozen=True, slots=True)
class VisionOk:
  text: str
  ok: Literal[True] = True


@dataclass(frozen=True, slots=True)
class VisionSkipped:
  skipped: Literal["ai_unconfigured", "ai_no_vision"]
  ok: Literal[False] = False


type VisionOutcome = VisionOk | VisionSkipped


async def transcribe_with_model(document: AiDocumentInput, *, tier: AiTier | None = None) -> VisionOutcome:
  ai = get_ai_service()
  result = await ai.extract_from_document(
    ExtractFromDocumentRequest(document=document, system=TRANSCRIBE_SYSTEM, instruction="Transcribe this page.", max_tokens=6000, tier=tier)
  )
  if not result.ok:
    return VisionSkipped(skipped="ai_no_vision" if result.skipped == "ai_no_vision" else "ai_unconfigured")
  text = js_trim(result.text)
  return VisionOk(text="" if is_reader_commentary(text) else text)


@dataclass(frozen=True, slots=True)
class ImageReadOk:
  pages: list[ReadPage]
  ok: Literal[True] = True


async def read_image_with_model(data: bytes, media_type: AiImageMediaType, *, tier: AiTier | None = None) -> ImageReadOk | VisionSkipped:
  out = await transcribe_with_model(ImageDocument(data=data, media_type=media_type), tier=tier)
  if not out.ok:
    return out
  return ImageReadOk(pages=[ReadPage(page_no=1, text=out.text, reader="claude_vision", has_text_layer=False)] if out.text else [])
