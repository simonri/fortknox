"""JS RegExp source, compiled with JS semantics in Python's `re` (for the patterns the lib/errors port carries over
verbatim).

Without the `u` flag a JS regex differs from Python's in exactly the places these patterns use:
- `\\d`, `\\w` and `\\b` are ASCII (Python's are Unicode for str patterns);
- `\\s` is JS WhiteSpace and LineTerminator (Python's also takes U+001C-U+001F and U+0085, and not U+FEFF);
- `.` stops at \\n, \\r, U+2028 and U+2029 (Python's only at \\n);
- `$` without the `m` flag is the end of input (Python's also matches before a final \\n).
`js_re` rewrites those tokens and leaves the rest as written. Flags: `i` (case-insensitive) only; `m`, `s`, `u`, `y`
and `v` are not supported, and `g` is meaningless here (Python's search keeps no lastIndex).
"""

import re
from functools import cache

_JS_SPACE = "\\t\\n\\v\\f\\r \\u00a0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000\\ufeff"
_WORD = "A-Za-z0-9_"
_ASCII_BOUNDARY = f"(?:(?<=[{_WORD}])(?![{_WORD}])|(?<![{_WORD}])(?=[{_WORD}]))"
_ASCII_NON_BOUNDARY = f"(?:(?<=[{_WORD}])(?=[{_WORD}])|(?<![{_WORD}])(?![{_WORD}]))"

_OUTSIDE = {
  "d": "[0-9]",
  "D": "[^0-9]",
  "w": f"[{_WORD}]",
  "W": f"[^{_WORD}]",
  "s": f"[{_JS_SPACE}]",
  "S": f"[^{_JS_SPACE}]",
  "b": _ASCII_BOUNDARY,
  "B": _ASCII_NON_BOUNDARY,
}
_INSIDE = {"d": "0-9", "w": _WORD, "s": _JS_SPACE}


def _translate(source: str) -> str:
  out: list[str] = []
  in_class = False
  i = 0
  while i < len(source):
    ch = source[i]
    if ch == "\\" and i + 1 < len(source):
      nxt = source[i + 1]
      if in_class and nxt in _INSIDE:
        out.append(_INSIDE[nxt])
      elif in_class and nxt in "DWSbB":
        raise ValueError(f"unsupported class escape \\{nxt} in {source!r}")
      elif not in_class and nxt in _OUTSIDE:
        out.append(_OUTSIDE[nxt])
      else:
        out.append(ch + nxt)
      i += 2
      continue
    if in_class:
      if ch == "]":
        in_class = False
      out.append(ch)
    elif ch == "[":
      in_class = True
      out.append(ch)
      if source[i + 1 : i + 2] == "^":
        out.append("^")
        i += 1
    elif ch == ".":
      out.append("[^\\n\\r\\u2028\\u2029]")
    elif ch == "$":
      out.append("\\Z")
    else:
      out.append(ch)
    i += 1
  return "".join(out)


@cache
def js_re(source: str, flags: str = "") -> re.Pattern[str]:
  """`new RegExp(source, flags)` as a Python pattern; use `.search` for `.test` and `.match` for a `^` anchor."""
  unsupported = set(flags) - {"i", "g"}
  if unsupported:
    raise ValueError(f"unsupported JS regex flags {''.join(sorted(unsupported))!r}")
  return re.compile(_translate(source), re.IGNORECASE if "i" in flags else 0)
