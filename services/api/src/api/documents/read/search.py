"""Page text search for people and agents alike (port of src/lib/documents/read/search.ts).

The function behind it (search_document_pages, websearch_to_tsquery in Swedish) wants every word; "Almi lån" finds
nothing when the pages say "Almi" and "kredit". A query of several words that finds nothing is retried with the words
joined by "or", so the reader gets the pages that mention any of them, best first.
"""

import re
from typing import Any
from uuid import UUID

from sqlalchemy.exc import DBAPIError

from api.common.js_error import database_error_fields
from api.common.js_regex import js_re
from api.documents import repository

# PageHit: `{document_id, page_no, file_name, headline, rank}`.
type PageHit = dict[str, Any]

# JS `\s+`.
_JS_SPACES_RE = js_re(r"\s+")
_CONNECTIVE_RE = re.compile(r"^(or|and|och|eller)$", re.IGNORECASE)


def _utf16_len(s: str) -> int:
  return len(s.encode("utf-16-le", "surrogatepass")) // 2


async def search_document_pages(session: Any, company_id: UUID | str, query: str, limit: int) -> list[PageHit]:
  hits = await _run(session, company_id, query, limit)
  if hits:
    return hits
  words = [w for w in _JS_SPACES_RE.split(query) if _utf16_len(w) >= 2 and not _CONNECTIVE_RE.match(w)]
  if len(words) < 2:
    return hits
  return await _run(session, company_id, " or ".join(words), limit)


async def _run(session: Any, company_id: UUID | str, query: str, limit: int) -> list[PageHit]:
  try:
    async with session.begin_nested():
      rows = await repository.search_document_pages(session, company_id, query, limit)  # type: ignore[arg-type]
  except Exception as err:
    fields = database_error_fields(err) if isinstance(err, DBAPIError) else None
    raise RuntimeError(f"page search failed: {fields['message'] if fields else err}") from err
  return [{**r, "document_id": str(r["document_id"])} for r in rows]
