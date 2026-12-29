"""Bokio uploads and the vouchers they sit on (port of src/lib/providers/bokio/attachments.ts, ported early by
import_export.api.03).

- GET /companies/{cid}/uploads: the list, carrying journalEntryId.
- GET /companies/{cid}/uploads/{id}/download: raw bytes (octet-stream).

The list has no filename and the download no real type, so the type comes from the list item's `contentType` and the
caller synthesises a name. The link between an upload and a verifikat is recovered from the Bokio journal entry's voucher
number ("V342"), which the SIE import preserves on journal_entries.source_voucher_series / source_voucher_number. Bokio
restarts at V1 every fiscal year, so callers must scope the match by the entry's date.
"""

import re
from dataclasses import dataclass
from typing import Any

from api.common.js_error import js_str
from api.mailer.community_templates import encode_uri_component
from api.migration_providers.bokio_client import BokioClient
from api.migration_providers.provider_dto import nullish
from api.migration_providers.provider_http import BinaryResource

_UPLOADS_PATH = "/uploads"
_JOURNAL_ENTRIES_PATH = "/journal-entries"
_PAGE_SIZE = 100
"""Bokio's pageSize caps at 100."""
_VOUCHER_NUMBER = re.compile(r"([A-Za-z]+)([0-9]+)")


@dataclass(frozen=True, slots=True)
class BokioVoucherRef:
  """A voucher reference parsed from a journalEntryNumber: the series letters, the number and the entry date
  (YYYY-MM-DD, None when Bokio left it out) that scopes the match to a fiscal year."""

  series: str
  number: int
  date: str | None


@dataclass(frozen=True, slots=True)
class BokioVoucherEvidence:
  id: str
  ref: BokioVoucherRef
  items: list[dict[str, Any]]
  """`{account, debit, credit}` with the account as a string."""
  reversing_journal_entry_id: str | None
  reversed_by_journal_entry_id: str | None


def _voucher_ref(entry: dict[str, Any]) -> BokioVoucherRef | None:
  match = _VOUCHER_NUMBER.fullmatch(js_str(nullish(entry.get("journalEntryNumber"), "")))
  return BokioVoucherRef(match[1], int(match[2]), entry.get("date")) if match else None


async def fetch_bokio_voucher_ref(client: BokioClient, access_token: str, company_id: str, entry_id: str) -> BokioVoucherEvidence:
  """Resolve only the invoice's referenced entry, within a bounded worker batch."""
  entry = await client.get(access_token, f"/companies/{encode_uri_component(company_id)}{_JOURNAL_ENTRIES_PATH}/{encode_uri_component(entry_id)}")
  ref = _voucher_ref(entry) if entry.get("id") == entry_id else None
  if ref is None or ref.number <= 0:
    raise RuntimeError("Bokio journal entry did not supply a matching, readable voucher reference")
  return BokioVoucherEvidence(
    id=entry["id"],
    ref=ref,
    items=[{**item, "account": js_str(item.get("account"))} for item in entry.get("items") or []],
    reversing_journal_entry_id=entry.get("reversingJournalEntryId"),
    reversed_by_journal_entry_id=entry.get("reversedByJournalEntryId"),
  )


async def _paginate(client: BokioClient, access_token: str, company_id: str, path: str) -> list[dict[str, Any]]:
  items: list[dict[str, Any]] = []
  page = 1
  while True:
    result = await client.get_page(access_token, company_id, path, page=page, page_size=_PAGE_SIZE)
    items += result.items
    page += 1
    if page > result.total_pages:
      return items


async def fetch_bokio_uploads(client: BokioClient, access_token: str, company_id: str) -> list[dict[str, Any]]:
  """Every upload (receipt) of a company: `{id, description, contentType, journalEntryId}`."""
  return await _paginate(client, access_token, company_id, _UPLOADS_PATH)


async def fetch_bokio_voucher_index(client: BokioClient, access_token: str, company_id: str) -> dict[str, BokioVoucherRef]:
  """GUID to voucher reference: an upload only carries the entry's GUID. Entries with an unparseable number are left
  out."""
  entries = await _paginate(client, access_token, company_id, _JOURNAL_ENTRIES_PATH)
  return {entry["id"]: ref for entry in entries if (ref := _voucher_ref(entry)) is not None}


async def download_bokio_upload(client: BokioClient, access_token: str, company_id: str, upload_id: str) -> BinaryResource:
  return await client.get_bytes(access_token, company_id, f"{_UPLOADS_PATH}/{upload_id}/download")
