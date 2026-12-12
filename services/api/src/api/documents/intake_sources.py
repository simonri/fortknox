"""The doors a document, a bank line or a ledger reaches Fortknox through, under one name each (port of
src/lib/intake/sources.ts, ported early by documents.delta.02 for getInboxItem's intake_source; the id type was a typed
stub of platform.delta.08 for InboxChannelContext.intake_source).

Four vocabularies name the door, each for its own table, and none of them can answer "where did this come from" on its
own: document_attachments.upload_source, invoice_inbox_items.source, invoice_inbox_items.channel_context.channel (and
channel_context.intake_source, the canonical id stamped by a writer that knows the door) and the processing_history
payload.channel. The canonical ids below are the one vocabulary the arrivals table uses too, so they are spelled once,
here. The mapping functions are pure: a reader that holds the legacy values gets the canonical id without a query.
"""

import re
from dataclasses import dataclass
from typing import Any, Literal, TypedDict, TypeGuard, get_args

type IntakeSourceId = Literal[
  "intake_email",
  "mailbox",
  "whatsapp",
  "upload",
  "peppol",
  "partner_api",
  "mcp",
  "migration",
  "system",
  "bank_feed",
  "bank_file",
  "sie",
  "billo",
  "kivra",
  "paypal",
  "portal",
]

INTAKE_SOURCE_IDS: tuple[IntakeSourceId, ...] = get_args(IntakeSourceId.__value__)

type IntakeSourceKind = Literal["document", "bank", "ledger"]

# The legacy invoice_inbox_items.source values (its CHECK).
type InboxItemSource = Literal["email", "upload", "whatsapp", "mail_hunt", "peppol"]


@dataclass(frozen=True, slots=True)
class IntakeSource:
  id: IntakeSourceId
  kind: IntakeSourceKind
  live: bool
  label_key: str


def _source(id: IntakeSourceId, kind: IntakeSourceKind, live: bool) -> IntakeSource:  # noqa: A002 (the TS name)
  return IntakeSource(id=id, kind=kind, live=live, label_key=f"intake_sources.{id}")


INTAKE_SOURCES: dict[IntakeSourceId, IntakeSource] = {
  "intake_email": _source("intake_email", "document", True),
  "mailbox": _source("mailbox", "document", True),
  "whatsapp": _source("whatsapp", "document", True),
  "upload": _source("upload", "document", True),
  "peppol": _source("peppol", "document", True),
  "partner_api": _source("partner_api", "document", True),
  "mcp": _source("mcp", "document", True),
  "migration": _source("migration", "ledger", True),
  "system": _source("system", "document", True),
  "bank_feed": _source("bank_feed", "bank", True),
  "bank_file": _source("bank_file", "bank", True),
  "sie": _source("sie", "ledger", True),
  "billo": _source("billo", "document", True),
  "kivra": _source("kivra", "document", True),
  "paypal": _source("paypal", "bank", False),
  "portal": _source("portal", "document", False),
}

_ID_SET: frozenset[str] = frozenset(INTAKE_SOURCE_IDS)


def is_intake_source_id(value: object) -> TypeGuard[IntakeSourceId]:
  return isinstance(value, str) and value in _ID_SET


# The callers that write upload_source 'api' and know which door they are.
type ApiUploadCaller = Literal["partner_api", "mcp", "migration", "bank_feed"]


class UploadSourceHints(TypedDict, total=False):
  caller: ApiUploadCaller | None
  file_name: str | None


# The file name of the bank sync's raw-answer archive.
_BANK_FEED_ARCHIVE_NAME = re.compile(r"^psd2-response_")


def intake_source_from_upload_source(upload_source: str | None, hints: UploadSourceHints | None = None) -> IntakeSourceId | None:
  """document_attachments.upload_source to the canonical id. 'api' cannot tell its doors apart on its own: the
  caller's hint wins, then the bank sync's archive name, else partner_api."""
  hints = hints or {}
  match upload_source:
    case "camera" | "file_upload" | "scan":
      return "upload"
    case "email":
      return "intake_email"
    case "e_invoice":
      return "peppol"
    case "system":
      return "system"
    case "whatsapp":
      return "whatsapp"
    case "mail_hunt":
      return "mailbox"
    case "api":
      caller = hints.get("caller")
      if caller:
        return caller
      file_name = hints.get("file_name")
      if file_name and _BANK_FEED_ARCHIVE_NAME.search(file_name):
        return "bank_feed"
      return "partner_api"
    case _:
      return None


def intake_source_from_inbox_source(source: str | None) -> IntakeSourceId | None:
  """invoice_inbox_items.source to the canonical id."""
  match source:
    case "email":
      return "intake_email"
    case "upload":
      return "upload"
    case "whatsapp":
      return "whatsapp"
    case "mail_hunt":
      return "mailbox"
    case "peppol":
      return "peppol"
    case _:
      return None


def intake_source_from_channel(channel: str | None) -> IntakeSourceId | None:
  """invoice_inbox_items.channel_context.channel to the canonical id."""
  match channel:
    case "whatsapp":
      return "whatsapp"
    case "mail_hunt":
      return "mailbox"
    case "peppol":
      return "peppol"
    case _:
      return None


def intake_source_from_processing_channel(channel: str | None) -> IntakeSourceId | None:
  """processing_history payload.channel to the canonical id: the inbox source values, plus 'mcp'; 'app' (an approval
  in the app) names no door."""
  if channel == "mcp":
    return "mcp"
  if channel == "app":
    return None
  return intake_source_from_inbox_source(channel)


class InboxItemIntakeInput(TypedDict, total=False):
  source: str | None
  channel_context: dict[str, Any] | None
  document_upload_source: str | None
  document_file_name: str | None


def intake_source_for_inbox_item(item: InboxItemIntakeInput) -> IntakeSourceId | None:
  """The door an inbox item came through: the canonical id a writer stamped, then its channel, then its source. An
  'upload' item is told apart by its document: 'api' on the document is an MCP upload (the dashboard writes
  file_upload), else the document's own door, else upload."""
  channel_context = item.get("channel_context") or {}
  stamped = channel_context.get("intake_source") if isinstance(channel_context, dict) else None
  if is_intake_source_id(stamped):
    return stamped
  channel = channel_context.get("channel") if isinstance(channel_context, dict) else None
  by_channel = intake_source_from_channel(channel) if isinstance(channel, str) else None
  if by_channel:
    return by_channel
  if item.get("source") != "upload":
    return intake_source_from_inbox_source(item.get("source"))
  if item.get("document_upload_source") == "api":
    return "mcp"
  return intake_source_from_upload_source(item.get("document_upload_source"), {"file_name": item.get("document_file_name")}) or "upload"


def inbox_source_for_intake(id: IntakeSourceId) -> InboxItemSource:  # noqa: A002 (the TS name)
  """The canonical id back to the legacy invoice_inbox_items.source a writer stores."""
  match id:
    case "intake_email":
      return "email"
    case "mailbox":
      return "mail_hunt"
    case "whatsapp":
      return "whatsapp"
    case "peppol":
      return "peppol"
    case _:
      return "upload"
