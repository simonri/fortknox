"""Skatteverket's skattekonto statement (src/lib/import/skattekonto-file/parser.ts). Stub (PLAN 4.10): ported by
import_export.api.12."""

from api.common.port_stub import PortStub


def detect_skattekonto_file(content: str, filename: str) -> bool:
  """detectSkattekontoFile: whether the file is a skattekonto statement, whose rows belong on 1630."""
  raise PortStub("src/lib/import/skattekonto-file/parser.ts:detectSkattekontoFile")
