"""JavaScript's global `parseFloat`, for code ported from TS that reads a number out of a string with it."""

import math
import re

from api.common.zod import js_trim

# What parseFloat accepts after leading whitespace: the longest prefix that is a decimal literal or Infinity.
_PARSE_FLOAT = re.compile(r"[+-]?(?:Infinity|(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)")


def js_parse_float(value: str) -> float:
  """parseFloat: NaN when no prefix of the (left-trimmed) string is a number."""
  match = _PARSE_FLOAT.match(js_trim(value))
  if match is None:
    return math.nan
  text = match.group(0)
  if text.endswith("Infinity"):
    return -math.inf if text.startswith("-") else math.inf
  return float(text)
