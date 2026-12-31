"""One search over the record, shared by the page and the agent tool (port of src/lib/arkiv/search.ts). Documents are
found by page text (best page first, with the matching passage) and by file name (any part of it, so a half-typed word
or a document nobody has read yet is found too), agreements by title or counterparty, facts by value or by the Swedish
name of the predicate. Every hit carries a record_ref and, where it was read from a page, the page. Retrieval only: how
a hit is titled for a person is the route's job. search_archive below is the answer an agent or an integration gets
(gnubok_search_records, GET /documents/search)."""

import math
from collections.abc import Collection
from typing import Literal, TypedDict, get_args
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.arkiv import repository
from api.arkiv.flag import is_arkiv_brain_enabled
from api.arkiv.list_records import originals_of
from api.arkiv.predicates import PREDICATE_LABELS
from api.common.db_error import db_error
from api.common.zod import js_trim
from api.documents.read.search import search_document_pages

SearchKind = Literal["document", "agreement", "fact"]
SEARCH_KINDS: tuple[SearchKind, ...] = get_args(SearchKind)

SEARCH_QUERY_MIN = 2
SEARCH_QUERY_MAX = 200
SEARCH_LIMIT_DEFAULT = 10
SEARCH_LIMIT_MAX = 50


class SearchItem(TypedDict):
  record_ref: str
  kind: SearchKind
  title: str
  snippet: str | None
  document_id: str | None
  page: int | None


def as_search_kind(value: object) -> SearchKind | None:
  """isSearchKind, answering the kind itself."""
  return next((kind for kind in SEARCH_KINDS if kind == value), None)


async def search_records(
  session: AsyncSession, company_id: UUID | str, raw_query: str, *, kinds: Collection[SearchKind] = (), limit: float = SEARCH_LIMIT_DEFAULT
) -> list[SearchItem]:
  """The hits in the order documents, agreements, facts; `kinds` empty means every kind."""
  query = js_trim(raw_query)
  if len(query) < SEARCH_QUERY_MIN:
    raise ValueError(f"query must be at least {SEARCH_QUERY_MIN} characters")
  wanted = set(kinds) or set(SEARCH_KINDS)
  limit = min(SEARCH_LIMIT_MAX, max(1, math.floor(limit)))
  items: list[SearchItem] = []

  if "document" in wanted:
    # Page text is matched on whole words; the file name on any part of it. The same documents the Arkiv table lists.
    hits = await search_document_pages(session, company_id, query, limit)
    named = await repository.search_file_names(session, company_id, query, limit)
    if named.error is not None:
      raise db_error(named.error)
    for hit in hits:
      document_id = str(hit["document_id"])
      items.append(
        {
          "record_ref": f"document:{document_id}",
          "kind": "document",
          "title": hit["file_name"],
          "snippet": hit["headline"],
          "document_id": document_id,
          "page": hit["page_no"],
        }
      )
    # A document whose pages matched is already there, with the passage; a name-only match follows, with no page.
    by_page = {str(hit["document_id"]) for hit in hits}
    for doc in named.rows:
      document_id = str(doc["id"])
      if document_id not in by_page:
        items.append(
          {"record_ref": f"document:{document_id}", "kind": "document", "title": doc["file_name"], "snippet": None, "document_id": document_id, "page": None}
        )

  if "agreement" in wanted:
    agreements = await repository.search_agreements(session, company_id, query, limit)
    if agreements.error is not None:
      raise db_error(agreements.error)
    for a in agreements.rows:
      parts = (a["kind"], a["counterparty_name"], f"till {a['ends_on']}" if a["ends_on"] else None)
      items.append(
        {
          "record_ref": f"agreement:{a['id']}",
          "kind": "agreement",
          "title": a["title"],
          "snippet": " · ".join(p for p in parts if p),
          "document_id": None,
          "page": None,
        }
      )

  if "fact" in wanted:
    facts = await repository.search_facts(session, company_id, query, limit)
    if facts.error is not None:
      raise db_error(facts.error)
    for f in facts.rows:
      items.append(
        {
          "record_ref": f"fact:{f['id']}",
          "kind": "fact",
          "title": f"{PREDICATE_LABELS.get(f['predicate'], f['predicate'])}: {f['value_text']}",
          "snippet": f"{f['subject_kind']}:{f['subject_id']}",
          "document_id": str(f["source_document_id"]) if f["source_document_id"] else None,
          "page": None,
        }
      )

  return items


class ArchiveSearchItem(SearchItem):
  duplicate_of: str | None
  """On a later copy of a document (the same file or the same text archived again), the earliest one's record_ref
  (originals_of): a sum counts each document once."""


class ArchiveSearch(TypedDict):
  items: list[ArchiveSearchItem]
  unread: int
  """Documents not read yet: their page text is not searched, only their file names."""


async def count_unread_documents(session: AsyncSession, company_id: UUID | str) -> int:
  """Documents not read yet, among the ones search reaches."""
  counted = await repository.unread_count(session, company_id)
  if counted.error is not None:
    raise db_error(counted.error)
  return counted.rows[0]["n"]


async def search_archive(
  session: AsyncSession, company_id: UUID | str, query: str, *, kinds: Collection[SearchKind] = (), limit: float = SEARCH_LIMIT_DEFAULT
) -> ArchiveSearch:
  """The archive searched for an agent or an integration, one answer for both doors (each words its own hint):
  search_records' hits, a later copy of a document marked with the original it copies, and how many documents are not
  read yet, so an empty answer from an archive nobody has read yet is not taken for "no such document". Agreements and
  facts are the brain's interpretations: outside it the documents are the archive, whatever kinds were asked for."""
  wanted: Collection[SearchKind] = kinds if is_arkiv_brain_enabled(company_id) else ("document",)
  items = await search_records(session, company_id, query, kinds=wanted, limit=limit)
  # Each hit counted once (seen 2026-09-25: one invoice archived twice summed twice).
  hit_ids = list(dict.fromkeys(i["document_id"] for i in items if i["document_id"]))
  originals = await originals_of(session, company_id, hit_ids) if hit_ids else {}
  marked: list[ArchiveSearchItem] = []
  for item in items:
    original = originals.get(item["document_id"]) if item["document_id"] else None
    marked.append({**item, "duplicate_of": f"document:{original}" if original else None})
  return {"items": marked, "unread": await count_unread_documents(session, company_id)}
