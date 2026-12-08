"""Example logger integration (port of src/extensions/general/example-logger/index.ts).

Minimal reference implementation that logs events. Not wired into the loader by default: add a line to
api.integrations.loader.FIRST_PARTY_ENTRY_POINTS (and its id to the schema) to activate. The TS wrote to
console.log; here the lines go through the structured logger with the same text.
"""

from typing import Any

from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.logger import create_logger
from api.events.types import DocumentUploaded, JournalEntryCommitted
from api.integrations.types import Extension, ExtensionContext, ExtensionEventHandler

_log = create_logger("example-logger")


async def _on_journal_entry_committed(payload: JournalEntryCommitted, _ctx: ExtensionContext | None) -> None:
  entry: dict[str, Any] = payload.entry
  _log.info(f"[example-logger] Journal entry committed: {format_voucher(entry)}: {entry.get('description')}")


async def _on_document_uploaded(payload: DocumentUploaded, _ctx: ExtensionContext | None) -> None:
  document: dict[str, Any] = payload.document
  _log.info(f"[example-logger] Document uploaded: {document.get('file_name')} ({str(document.get('sha256_hash') or '')[:12]}…)")


example_logger_extension = Extension(
  id="example-logger",
  name="Example Logger",
  version="0.1.0",
  event_handlers=[
    ExtensionEventHandler(event_type="journal_entry.committed", handler=_on_journal_entry_committed),
    ExtensionEventHandler(event_type="document.uploaded", handler=_on_document_uploaded),
  ],
)
