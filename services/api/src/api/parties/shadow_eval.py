"""What the parties shadow evaluations share (scripts/parties/eval-preclassifier.ts and eval-selection.ts): reading a
JSONL file, the `r4` rounding, and writing the report as `JSON.stringify(report, null, 2)` writes it, so a report from
the port reads exactly like one from Accounted.
"""

import math
import os
import re
from pathlib import Path
from typing import Any

from api.ai.types import AiUsage
from api.common.js_json import js_key_order, js_number, js_string, json_parse

_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def read_jsonl(path: str) -> list[Any]:
  """readFileSync(path, 'utf8').split('\\n').filter(Boolean).map(JSON.parse)."""
  return [json_parse(line) for line in Path(path).read_text(encoding="utf-8").split("\n") if line]


def resolve_path(path: str) -> str:
  """node:path resolve(): absolute, normalised, symlinks left alone."""
  return os.path.abspath(path)


def utf8(value: str) -> bytes:
  """The bytes Node hashes for a string: a lone surrogate becomes U+FFFD."""
  return _LONE_SURROGATE.sub("�", value).encode("utf-8")


def r4(x: float) -> float:
  """Math.round(x * 10000) / 10000 (NaN stays NaN)."""
  if math.isnan(x):
    return x
  return math.floor(x * 10000 + 0.5) / 10000


def js_div(a: float, b: float) -> float:
  """a / b as JS divides: 0 / 0 is NaN (the scores never divide a non-zero count by zero)."""
  if b == 0:
    return math.nan if a == 0 else math.copysign(math.inf, a)
  return a / b


def js_text(value: Any) -> str:
  """A value interpolated into a template string: `${x}`."""
  if value is None:
    return "null"
  if isinstance(value, bool):
    return "true" if value else "false"
  if isinstance(value, float) and math.isnan(value):
    return "NaN"
  if isinstance(value, float) and math.isinf(value):
    return "Infinity" if value > 0 else "-Infinity"
  if isinstance(value, int | float):
    return js_number(value)
  return str(value)


def usage_json(usage: AiUsage) -> dict[str, Any]:
  """The AI SDK usage object the TS reports carried (lib/ai/types.ts AiUsage)."""
  return {
    "inputTokens": usage.input_tokens,
    "outputTokens": usage.output_tokens,
    "cacheCreationInputTokens": usage.cache_creation_input_tokens,
    "cacheReadInputTokens": usage.cache_read_input_tokens,
  }


def js_pretty(value: Any, indent: str = "") -> str:
  """JSON.stringify(value, null, 2): NaN and the infinities as null, numbers as JS prints them, integer-like keys
  first."""
  inner = indent + "  "
  if value is None:
    return "null"
  if isinstance(value, bool):
    return "true" if value else "false"
  if isinstance(value, int | float):
    return js_number(value)
  if isinstance(value, str):
    return js_string(value)
  if isinstance(value, list | tuple):
    if not value:
      return "[]"
    return "[\n" + ",\n".join(inner + js_pretty(v, inner) for v in value) + "\n" + indent + "]"
  if isinstance(value, dict):
    items = {str(k): v for k, v in value.items()}
    if not items:
      return "{}"
    return "{\n" + ",\n".join(f"{inner}{js_string(k)}: {js_pretty(items[k], inner)}" for k in js_key_order(items)) + "\n" + indent + "}"
  raise TypeError(f"Not a JSON value: {type(value).__name__}")


def write_report(path: str, report: dict[str, Any]) -> None:
  """writeFileSync(path, JSON.stringify(report, null, 2))."""
  Path(path).write_text(js_pretty(report), encoding="utf-8")
