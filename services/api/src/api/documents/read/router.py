"""Decide how a document is read and read it (port of src/lib/documents/read/router.ts). Text layers first (local,
free, with word boxes), the model only for scanned pages and photos.

The modules are reached through their module objects (`pdf.read_pdf_text_layer`, ...) so a test can stand in for one,
as the TS tests mocked them.
"""

import dataclasses
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import anyio

from api.ai.types import PdfDocument
from api.documents.read import image, office, pdf, text, vision
from api.documents.read.types import ModelSkipReason, ReadOk, ReadOptions, ReadOutcome, ReadPage, ReadSkipped, reader_for_mime

# How many pages the model reads at once for one document.
MODEL_PAGE_CONCURRENCY = 3


async def map_limit[T, R](items: list[T], limit: int, fn: Callable[[T], Awaitable[R]]) -> list[R]:
  """Each item through fn, at most `limit` at a time, results in the items' order. A failure comes out as the error
  fn raised, not wrapped in the task group's ExceptionGroup, as Promise.all rejected with it: the store stamps its
  message and tells a missing reader (ReaderUnavailableError) from a broken document by its type."""
  out: list[R | None] = [None] * len(items)
  position = 0
  # One failed item fails the whole map, so the other workers take no new items after it: a reading that is already
  # lost (a page the provider did not answer) went on sending the pages behind it to the model.
  failed = False

  async def worker() -> None:
    nonlocal position, failed
    while position < len(items) and not failed:
      i = position
      position += 1
      try:
        out[i] = await fn(items[i])
      except BaseException:
        failed = True
        raise

  try:
    async with anyio.create_task_group() as tg:
      for _ in range(min(limit, len(items))):
        tg.start_soon(worker)
  except ExceptionGroup as group:
    first: BaseException = group
    while isinstance(first, BaseExceptionGroup):
      first = first.exceptions[0]  # pyright: ignore[reportUnknownMemberType]
    raise first from None
  return out  # type: ignore[return-value]


@dataclass(frozen=True, slots=True)
class _Candidate:
  page_no: int
  picture: bool


async def read_document_bytes(data: bytes, mime_type: str | None, opts: ReadOptions | None = None) -> ReadOutcome:
  opts = opts or ReadOptions(allow_model=True)
  reader = reader_for_mime(mime_type)
  if reader is None:
    return ReadSkipped(skipped="unsupported_mime")
  if reader == "structured":
    return ReadSkipped(skipped="structured")
  if len(data) == 0:
    return ReadSkipped(skipped="empty")

  if reader == "pdf_text":
    local = await pdf.read_pdf_text_layer(data)
    pages: list[ReadPage] = list(local.pages)
    # Scanned pages first, then pictures inside text pages (a table pasted as an image); a budget takes them in that
    # order.
    candidates = [_Candidate(n, False) for n in local.pages_needing_vision] + [_Candidate(n, True) for n in local.pages_with_images]
    partial: ModelSkipReason | None = None
    wanted = candidates
    if candidates and not opts.allow_model:
      partial = "ai_gated"
      wanted = []
    elif opts.max_model_pages is not None and len(candidates) > opts.max_model_pages:
      partial = "budget"
      wanted = candidates[: opts.max_model_pages]

    # The model reads pages a few at a time: one after the other, a 20-page scan was a minute-long wait.
    async def transcribe(c: _Candidate) -> tuple[_Candidate, vision.VisionOutcome]:
      single = await pdf.extract_single_page_pdf(data, c.page_no)
      return c, await vision.transcribe_with_model(PdfDocument(data=single, file_name=f"page-{c.page_no}.pdf"), tier=opts.tier)

    for c, out in await map_limit(wanted, MODEL_PAGE_CONCURRENCY, transcribe):
      if not out.ok:
        partial = "ai_unconfigured"
        continue
      if not out.text:
        continue
      if c.picture:
        # The text layer stays until the model has read the whole page.
        at = next((i for i, p in enumerate(pages) if p.page_no == c.page_no), -1)
        if at >= 0:
          pages[at] = dataclasses.replace(pages[at], text=out.text, reader="claude_vision", has_text_layer=True)
      else:
        pages.append(ReadPage(page_no=c.page_no, text=out.text, reader="claude_vision", has_text_layer=False))
    pages.sort(key=lambda p: p.page_no)
    # Text pages are worth keeping on their own; the scanned ones wait for the model.
    if not pages:
      return ReadSkipped(skipped=partial or "empty")
    reader_used = "pdf_text" if local.pages else "claude_vision"
    return ReadOk(pages=pages, reader=reader_used, page_count=local.page_count, partial=partial)

  if reader == "claude_vision":
    if not opts.allow_model:
      return ReadSkipped(skipped="ai_gated")
    fitted = await image.fit_image_for_model(data, mime_type or "")
    if fitted is None:
      return ReadSkipped(skipped="unsupported_mime")
    read = await vision.read_image_with_model(fitted.data, fitted.media_type, tier=opts.tier)
    if not read.ok:
      return ReadSkipped(skipped="ai_unconfigured")
    if not read.pages:
      return ReadSkipped(skipped="empty")
    return ReadOk(pages=read.pages, reader="claude_vision", page_count=1)

  if reader == "office":
    office_pages = await office.read_office_document(data, mime_type)
    if not office_pages:
      return ReadSkipped(skipped="empty")
    return ReadOk(pages=office_pages, reader="office", page_count=len(office_pages))

  text_pages = text.read_text_document(data, mime_type or "")
  if not text_pages:
    return ReadSkipped(skipped="empty")
  return ReadOk(pages=text_pages, reader=reader, page_count=1)
