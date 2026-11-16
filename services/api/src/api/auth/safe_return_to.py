"""Same-origin return paths (port of src/lib/auth/safe-return-to.ts).

`safe_return_to(value, fallback)` returns the normalised path-with-search-and-hash when `value` is a same-origin
relative path, else `fallback`. The TS resolved the value with `new URL(value, 'https://gnubok.invalid')`; a value
that starts with a single '/' always resolves against that base, so what matters is the WHATWG path, query and
fragment serialisation, which `_resolve_absolute_path` reproduces for exactly those inputs.
"""

import re

_TAB_OR_NEWLINE = re.compile(r"[\t\n\r]")

# WHATWG percent-encode sets (special scheme): C0 controls and everything above ASCII, plus these.
_FRAGMENT_SET = frozenset(' "<>`')
_QUERY_SET = frozenset(" \"#<>'")
_PATH_SET = frozenset(' "#<>?`{}')
_SINGLE_DOT = {".", "%2e"}
_DOUBLE_DOT = {"..", ".%2e", "%2e.", "%2e%2e"}


def _encode(text: str, extra: frozenset[str]) -> str:
  out: list[str] = []
  for ch in text:
    if ord(ch) < 0x20 or ord(ch) > 0x7E or ch in extra:
      out.extend(f"%{b:02X}" for b in ch.encode("utf-8", "surrogatepass"))
    else:
      out.append(ch)
  return "".join(out)


def _resolve_absolute_path(value: str) -> str:
  """pathname + search + hash of `new URL(value, 'https://x')` for a `value` starting with '/' (not '//' or '/\\')."""
  rest = _TAB_OR_NEWLINE.sub(
    "", value.strip("\x00\x01\x02\x03\x04\x05\x06\x07\x08\t\n\x0b\x0c\r\x0e\x0f\x10\x11\x12\x13\x14\x15\x16\x17\x18\x19\x1a\x1b\x1c\x1d\x1e\x1f ")
  )
  fragment: str | None = None
  query: str | None = None
  if "#" in rest:
    rest, fragment = rest.split("#", 1)
  if "?" in rest:
    rest, query = rest.split("?", 1)

  segments: list[str] = []
  parts = re.split(r"[/\\]", rest)[1:]
  for index, part in enumerate(parts):
    last = index == len(parts) - 1
    lowered = part.lower()
    if lowered in _DOUBLE_DOT:
      if segments:
        segments.pop()
      if last:
        segments.append("")
    elif lowered in _SINGLE_DOT:
      if last:
        segments.append("")
    else:
      segments.append(_encode(part, _PATH_SET))

  path = "/" + "/".join(segments)
  search = f"?{_encode(query, _QUERY_SET)}" if query else ""
  hash_ = f"#{_encode(fragment, _FRAGMENT_SET)}" if fragment else ""
  return path + search + hash_


def _rejected_prefix(path: str) -> bool:
  return path.startswith(("//", "/\\", "/@"))


def safe_return_to(value: str | None, fallback: str) -> str:
  if not value:
    return fallback
  if not value.startswith("/"):
    return fallback
  # Reject protocol-relative and the two known browser-quirk forms.
  if _rejected_prefix(value):
    return fallback
  path = _resolve_absolute_path(value)
  # Re-check the NORMALISED path: dot segments can turn an innocent input into '//evil.com' or '/@evil.com'.
  if not path.startswith("/") or _rejected_prefix(path):
    return fallback
  return path
