"""Text embedded in a LIKE/ILIKE pattern: the one helper the ledger's searches and the blocks' share (port of
src/lib/supabase/like-pattern.ts)."""

from api.common.js_error import js_slice

MAX_LIKE_NEEDLE_LENGTH = 200
"""Cap on supplier / merchant names before they enter an ILIKE pattern, to bound query work and avoid pathological
inputs degrading the index scan."""


def _js_length(value: str) -> int:
  return len(value.encode("utf-16-le", "surrogatepass")) // 2


def escape_like_pattern(value: str) -> str:
  """Escape LIKE/ILIKE wildcards (`%`, `_`, `\\`) and truncate to a safe length before embedding the value in an
  ILIKE pattern. Parameter binding already handles SQL injection; this prevents silent over-matching on names like
  "50% Off AB" and bounds DB work on long inputs. The cap counts UTF-16 code units, as the TS string length does."""
  truncated = js_slice(value, MAX_LIKE_NEEDLE_LENGTH) if _js_length(value) > MAX_LIKE_NEEDLE_LENGTH else value
  return truncated.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
