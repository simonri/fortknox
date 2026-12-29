"""The bank's camt.054 notification of incoming payments (src/lib/import/camt054/parser.ts). Stub (PLAN 4.10): ported by
import_export.api.19."""

from typing import Any

from api.common.port_stub import PortStub


def detect_camt054(content: str) -> bool:
  """detectCamt054: whether the text is a camt.054 notification."""
  raise PortStub("src/lib/import/camt054/parser.ts:detectCamt054")


def parse_camt054(content: str) -> dict[str, Any]:
  """The file's deposits, under the parse result's TS keys (deposits, rejected_deposits, date_from, date_to, issues)."""
  raise PortStub("src/lib/import/camt054/parser.ts:parseCamt054")
