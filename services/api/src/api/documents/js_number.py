"""JS `parseInt(raw, 10)` for the documents routes and crons (GET /documents limit/offset, DOCUMENT_VERIFY_BATCH_SIZE).

parseInt skips leading JS whitespace (WhiteSpace and LineTerminator, U+FEFF included, U+001C-U+001F and U+0085 not),
takes an optional sign and then ASCII digits only. Python's Unicode `\\s` and `\\d` would read '٣' as 3 and '\\x1c5' as 5,
where Node gives NaN, and would refuse '\\ufeff7', where Node gives 7.
"""

from api.common.js_regex import js_re

_LEADING_INT = js_re(r"^\s*([+-]?\d+)")


def js_parse_int(raw: str) -> int | None:
  """parseInt(raw, 10); None for NaN."""
  match = _LEADING_INT.match(raw)
  return int(match.group(1)) if match else None
