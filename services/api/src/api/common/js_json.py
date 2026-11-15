"""JSON.stringify for the values a parsed JSON body holds, so hashes and length caps computed over it match the TS.

Differences from `json.dumps` that matter: no spaces, non-ASCII left as is, numbers printed as JS prints them
(`1.0` is `1`, `1e21` is `1e+21`, `1e-7` is `1e-7`), and NaN/Infinity become `null`.
"""

import json
import math
import re
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import BaseModel


def _reject_constant(name: str) -> Any:
  raise ValueError(f"{name} is not JSON")


def json_parse(text: str | bytes) -> Any:
  """JSON.parse, or `await request.json()` for raw body bytes: like json.loads, but NaN, Infinity and -Infinity are
  refused as JS refuses them. Bytes are decoded as fetch's Body.text() does (UTF-8, a leading BOM dropped,
  invalid sequences replaced)."""
  if isinstance(text, bytes | bytearray):
    text = bytes(text).decode("utf-8", errors="replace").removeprefix("\ufeff")
  return json.loads(text, parse_constant=_reject_constant)


def js_number(value: int | float) -> str:
  """Number.prototype.toString for a JSON number. An int is first made the double JSON.parse would make of it (an
  integer too large for a double is Infinity, printed `null` as JSON.stringify does)."""
  if isinstance(value, bool):
    return "true" if value else "false"
  if isinstance(value, int):
    try:
      value = float(value)
    except OverflowError:
      return "null"
  if not math.isfinite(value):
    return "null"
  if value == 0:
    return "0"
  # repr gives the shortest round-trip digits, as JS does; only the layout differs.
  parts = Decimal(repr(abs(value))).as_tuple()
  digits = "".join(map(str, parts.digits)).rstrip("0")
  exp = int(parts.exponent) + len(parts.digits) - 1  # power of ten of the first digit
  sign = "-" if value < 0 else ""
  # JS uses exponent form only below 1e-6 or at/above 1e21.
  if -7 < exp < 21:
    point = exp + 1  # digits before the decimal point
    if point <= 0:
      return f"{sign}0.{'0' * -point}{digits}"
    if point >= len(digits):
      return f"{sign}{digits}{'0' * (point - len(digits))}"
    return f"{sign}{digits[:point]}.{digits[point:]}"
  lead, rest = digits[0], digits[1:]
  return f"{sign}{lead}{'.' + rest if rest else ''}e{'+' if exp > 0 else '-'}{abs(exp)}"


_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def js_string(value: str) -> str:
  """JSON.stringify of a string: non-ASCII kept, a lone surrogate written as a lowercase `\\udXXX` escape
  (well-formed JSON.stringify, ES2019), so the result always encodes as UTF-8."""
  return _LONE_SURROGATE.sub(lambda m: f"\\u{ord(m.group()):04x}", json.dumps(value, ensure_ascii=False))


def js_stringify(value: Any) -> str:
  """JSON.stringify(value) without indentation."""
  if value is None:
    return "null"
  if isinstance(value, bool):
    return "true" if value else "false"
  if isinstance(value, int | float):
    return js_number(value)
  if isinstance(value, str):
    return js_string(value)
  if isinstance(value, list | tuple):
    return "[" + ",".join(js_stringify(v) for v in value) + "]"
  if isinstance(value, dict):
    items = {str(k): v for k, v in value.items()}
    return "{" + ",".join(f"{js_string(k)}:{js_stringify(items[k])}" for k in js_key_order(items)) + "}"
  raise TypeError(f"Not a JSON value: {type(value).__name__}")


_MAX_ARRAY_INDEX = 2**32 - 2


def _array_index(key: str) -> int | None:
  if key == "0" or (key[:1] in "123456789" and key.isascii() and key.isdigit()):
    number = int(key)
    if number <= _MAX_ARRAY_INDEX:
      return number
  return None


def js_key_order(value: dict[str, Any]) -> list[str]:
  """The order JS enumerates an object's own keys (OrdinaryOwnPropertyKeys): array-index keys ('0', or digits
  without a leading zero up to 2^32 - 2) first in ascending numeric order, then the others in insertion order."""
  indexed = sorted((n, k) for k in value if (n := _array_index(k)) is not None)
  return [k for _, k in indexed] + [k for k in value if _array_index(k) is None]


def to_js_value(value: Any) -> Any:
  """The JSON value the TS saw for a Python service result: Decimal (a Postgres numeric) is a JS number, a date
  is 'YYYY-MM-DD' (Postgres date over PostgREST), a datetime is Date.prototype.toISOString (UTC, milliseconds,
  'Z'; a naive one is taken as UTC), a UUID its string, a pydantic model its JSON dump. Containers are converted
  recursively; anything else is left for js_stringify to accept or refuse."""
  if isinstance(value, bool | int | float | str) or value is None:
    return value
  if isinstance(value, Decimal):
    return float(value)
  if isinstance(value, datetime):
    utc = value.astimezone(UTC) if value.tzinfo else value
    return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"
  if isinstance(value, date):
    return value.isoformat()
  if isinstance(value, UUID):
    return str(value)
  if isinstance(value, BaseModel):
    return to_js_value(value.model_dump(mode="python"))
  if isinstance(value, dict):
    return {str(k): to_js_value(v) for k, v in value.items()}
  if isinstance(value, list | tuple):
    return [to_js_value(v) for v in value]
  return value


_JS_WHITESPACE = " \t\n\v\f\r                 　﻿"
_DECIMAL = re.compile(r"[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?", re.ASCII)
_RADIX = re.compile(r"0[xX][0-9a-fA-F]+|0[oO][0-7]+|0[bB][01]+", re.ASCII)


def js_to_number(raw: str) -> float:
  """Number(string): trimmed, empty is 0, decimal or 0x/0o/0b literals, [+-]Infinity, NaN for anything else."""
  text = raw.strip(_JS_WHITESPACE)
  if not text:
    return 0.0
  if text in ("Infinity", "+Infinity"):
    return math.inf
  if text == "-Infinity":
    return -math.inf
  if _RADIX.fullmatch(text):
    return float(int(text, 0))
  if _DECIMAL.fullmatch(text):
    return float(text)
  return math.nan


def utf16_sort_key(value: str) -> bytes:
  """Array.prototype.sort's default order: by UTF-16 code units."""
  return value.encode("utf-16-be", "surrogatepass")
