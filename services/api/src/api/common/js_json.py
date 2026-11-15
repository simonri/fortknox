"""JSON.stringify for the values a parsed JSON body holds, so hashes and length caps computed over it match the TS.

Differences from `json.dumps` that matter: no spaces, non-ASCII left as is, numbers printed as JS prints them
(`1.0` is `1`, `1e21` is `1e+21`, `1e-7` is `1e-7`), and NaN/Infinity become `null`.
"""

import json
import math
import re
from typing import Any


def js_number(value: int | float) -> str:
  """Number.prototype.toString for a finite double (an int is printed as the double it would be in JS)."""
  if isinstance(value, bool):
    return "true" if value else "false"
  if isinstance(value, int):
    value = float(value) if abs(value) >= 2**53 else value
    if isinstance(value, int):
      return str(value)
  if not math.isfinite(value):
    return "null"
  if value == 0:
    return "0"
  if value.is_integer() and abs(value) < 1e21:
    return str(int(value))
  text = repr(value)  # shortest round-trip digits, as JS
  mantissa, _, exponent = text.partition("e")
  if not exponent:
    return text
  exp = int(exponent)
  digits = mantissa.replace(".", "").replace("-", "").rstrip("0") or "0"
  sign = "-" if value < 0 else ""
  # JS switches to exponent form only below 1e-6 or at/above 1e21; repr does so earlier (1e16).
  if -7 < exp < 21:
    point = exp + 1  # position of the decimal point after the first digit
    if point <= 0:
      return f"{sign}0.{'0' * -point}{digits}"
    if point >= len(digits):
      return f"{sign}{digits}{'0' * (point - len(digits))}"
    return f"{sign}{digits[:point]}.{digits[point:]}"
  lead, rest = digits[0], digits[1:]
  return f"{sign}{lead}{'.' + rest if rest else ''}e{'+' if exp > 0 else '-'}{abs(exp)}"


def js_string(value: str) -> str:
  return json.dumps(value, ensure_ascii=False)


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
    return "{" + ",".join(f"{js_string(str(k))}:{js_stringify(v)}" for k, v in value.items()) + "}"
  raise TypeError(f"Not a JSON value: {type(value).__name__}")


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
