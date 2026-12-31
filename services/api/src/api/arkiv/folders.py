"""The archive as folders, the Dokument tree (port of src/lib/arkiv/folders.ts): every document type has one shelf, in a
fixed order that reads from the rare and long-lived (agreements, authority letters, corporate records) to the many and
routine (receipts, invoices, statements), then the booked documents with no type (the verifikat says what they are),
with the documents nobody has typed yet last, where their question is visible."""

from collections.abc import Iterable, Mapping
from typing import Any, Literal, NamedTuple, TypedDict, get_args

from api.common.js_collation import root_collation_key
from api.documents.archive_folders import FolderMode
from api.documents.classify.taxonomy import DOC_TYPES

FolderKey = Literal[
  "agreements",
  "authority",
  "corporate",
  "receipts",
  "supplier_invoices",
  "customer_invoices",
  "bank_statements",
  "other",
  "booked",
  "untyped",
]

FOLDER_ORDER: tuple[FolderKey, ...] = get_args(FolderKey)

OPEN_BY_DEFAULT_MAX = 12
"""A folder with at most this many documents opens on arrival; a bigger one is a heading until clicked."""


def folder_for(doc_type: str | None, booked: bool = False) -> FolderKey:
  """Which shelf a document sits on: a booked one with no type is a verifikat's underlag, not a question."""
  if not doc_type:
    return "booked" if booked else "untyped"
  if doc_type.startswith("agreement."):
    return "agreements"
  if doc_type.startswith(("registration.", "filing.", "decision.")):
    return "authority"
  if doc_type.startswith("minutes.") or doc_type in ("share_subscription_list", "annual_report"):
    return "corporate"
  if doc_type == "receipt":
    return "receipts"
  if doc_type in ("supplier_invoice", "credit_note"):
    return "supplier_invoices"
  if doc_type == "customer_invoice":
    return "customer_invoices"
  if doc_type in ("bank_statement", "tax_account_statement"):
    return "bank_statements"
  return "other"


def as_folder_key(value: str) -> FolderKey | None:
  """isFolderKey, answering the key itself."""
  return next((key for key in FOLDER_ORDER if key == value), None)


class TypeCount(TypedDict):
  doc_type: str
  count: int


class FolderCount(TypedDict):
  """A folder's count and type mix over the whole archive (arkiv_document_type_counts), not over a loaded page."""

  key: FolderKey
  count: int
  types: list[TypeCount]


def folders_from_counts(counts: Iterable[Mapping[str, Any]]) -> list[FolderCount]:
  """Type counts from the database (`{doc_type, booked, n}`) sorted into folders, in FOLDER_ORDER, empty ones left out."""
  by_key: dict[FolderKey, dict[str, int]] = {}
  for row in counts:
    n = row["n"]
    if n <= 0:
      continue
    doc_type = row["doc_type"]
    types = by_key.setdefault(folder_for(doc_type, bool(row.get("booked"))), {})
    types[doc_type or ""] = types.get(doc_type or "", 0) + n
  return [
    {
      "key": key,
      "count": sum(by_key[key].values()),
      "types": sorted(
        ({"doc_type": doc_type, "count": count} for doc_type, count in by_key[key].items() if doc_type),
        key=lambda t: (-t["count"], root_collation_key(t["doc_type"])),
      ),
    }
    for key in FOLDER_ORDER
    if key in by_key
  ]


class FolderQuery(NamedTuple):
  mode: FolderMode
  types: list[str] | None


def folder_query(key: FolderKey) -> FolderQuery:
  """Which rows a folder holds, as arkiv_document_page takes it: the untyped folder the loose rows with no type, the
  booked folder the booked rows with no type, the other folder every typed row no other folder names (so a type the
  taxonomy has since dropped is never lost), every other folder its own types."""
  if key == "untyped":
    return FolderQuery("untyped", None)
  if key == "booked":
    return FolderQuery("booked", None)
  if key == "other":
    return FolderQuery("not_in", [t for t in DOC_TYPES if folder_for(t) != "other"])
  return FolderQuery("in", [t for t in DOC_TYPES if folder_for(t) == key])


def open_by_default(count: int) -> bool:
  """Small folders open on arrival; a large untyped one is history still being read, not a pile to sort."""
  return count <= OPEN_BY_DEFAULT_MAX
