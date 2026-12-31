"""Every document of a kind or period, complete and in pages (port of src/lib/arkiv/list-records.ts). Search ranks pages and
stops at a cap, so an agent gathering documents pages through this instead. It lists raw facts about the file only: its name,
type, upload time, page count, whether it has been read, the verifikat it sits on, and whether the same text is already
archived under another row. Nothing a model read out of it."""

import math
from collections.abc import Sequence
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.arkiv import repository
from api.arkiv.folders import FOLDER_ORDER, as_folder_key, folder_for
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.db_error import db_error
from api.documents.classify.taxonomy import DOC_TYPES, is_doc_type
from api.documents.locked_period import fill_type_from_classification

LIST_LIMIT_DEFAULT = 100
LIST_LIMIT_MAX = 200


class ListedRecord(TypedDict):
  record_ref: str
  file_name: str
  doc_type: str | None
  uploaded_at: str
  page_count: int | None
  read: bool
  voucher: str | None
  duplicate_of: str | None
  """The earliest archived document with the same file or the same text; set on the later copies, so a sum counts each once."""


class ListRecordsResult(TypedDict):
  items: list[ListedRecord]
  total: int
  next_offset: int | None


def types_for(type_: str | None) -> list[str] | None:
  """The doc_types a type filter stands for: a doc_type (receipt, agreement.loan...) or a folder. None for no filter and for
  `untyped`, which holds the documents without one."""
  if not type_ or type_ == "untyped":
    return None
  if is_doc_type(type_):
    return [type_]
  if as_folder_key(type_):
    return [t for t in DOC_TYPES if folder_for(t) == type_]
  raise ValueError(f'Unknown type "{type_}": pass a doc_type or one of {", ".join(FOLDER_ORDER)}')


async def list_records(
  session: AsyncSession,
  company_id: UUID | str,
  *,
  type_: str | None = None,
  uploaded_from: str | None = None,
  uploaded_to: str | None = None,
  file_name_contains: str | None = None,
  offset: float | None = None,
  limit: float | None = None,
) -> ListRecordsResult:
  size = min(LIST_LIMIT_MAX, max(1, math.floor(LIST_LIMIT_DEFAULT if limit is None else limit)))
  start = max(0, math.floor(offset or 0))
  total, page = await repository.list_documents(
    session,
    company_id,
    untyped=type_ == "untyped",
    types=types_for(type_),
    uploaded_from=uploaded_from,
    uploaded_to=uploaded_to,
    file_name_contains=file_name_contains,
    offset=start,
    limit=size,
  )
  if page.error is not None:
    raise db_error(page.error, "list failed")
  rows = page.rows
  if not rows:
    return {"items": [], "total": total, "next_offset": None}
  # A document tied to a closed or locked period keeps its type on the classification (api.documents.locked_period).
  await fill_type_from_classification(session, rows)

  entries = await repository.entry_vouchers(session, [r["journal_entry_id"] for r in rows if r["journal_entry_id"]])
  if entries.error is not None:
    raise db_error(entries.error, "list failed")
  voucher_of = {e["id"]: format_voucher(e) for e in entries.rows}
  originals = await originals_of(session, company_id, [r["id"] for r in rows])
  items: list[ListedRecord] = [
    {
      "record_ref": f"document:{r['id']}",
      "file_name": r["file_name"],
      "doc_type": r["doc_type"],
      "uploaded_at": r["created_at"],
      "page_count": r["page_count"],
      "read": bool(r["pages_read_at"]) and not r["read_error"],
      "voucher": voucher_of.get(r["journal_entry_id"]),
      "duplicate_of": f"document:{original}" if (original := originals.get(str(r["id"]))) else None,
    }
    for r in rows
  ]
  following = start + len(rows)
  return {"items": items, "total": total, "next_offset": following if following < total else None}


async def originals_of(session: AsyncSession, company_id: UUID | str, document_ids: Sequence[Any]) -> dict[str, str]:
  """The earliest archived copy of each document that has one, by the same file (byte hash) or the same text (content hash:
  the same photo sent twice can be read slightly differently each time): id to original id. Used wherever documents are
  listed to an agent (list_records, a verifikat's attachments, search hits), so a sum counts each document once."""
  found = await repository.earliest_copies(session, company_id, document_ids)
  if found.error is not None:
    raise db_error(found.error, "duplicates failed")
  return {row["id"]: row["original"] for row in found.rows}
