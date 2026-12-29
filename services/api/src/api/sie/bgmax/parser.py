"""Bankgirot's BG Max deposit specification (src/lib/import/bgmax/parser.ts). Stub (PLAN 4.10): ported by
import_export.api.19."""

from typing import Any

from api.common.port_stub import PortStub


def detect_bg_max(content: str) -> bool:
  """detectBgMax: whether the text is a BG Max file."""
  raise PortStub("src/lib/import/bgmax/parser.ts:detectBgMax")


def parse_bg_max(content: str) -> dict[str, Any]:
  """The file's deposits, under the parse result's TS keys (deposits, rejected_deposits, test_file, date_from, date_to, issues)."""
  raise PortStub("src/lib/import/bgmax/parser.ts:parseBgMax")
