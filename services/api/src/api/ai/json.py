"""Pull a JSON object out of a model answer (port of lib/ai/json.ts)."""

import json
from typing import Any

# Bounds for the candidate scan. Real model output is already capped by the caller's max_tokens (roughly 33 KB of
# text at 8192 tokens), so genuine responses never come near these; they exist so pathological or adversarially
# brace-laden text cannot make the scan quadratic. Oversized or exhausted inputs fall through to the raw text and
# land in the caller's existing parse-failure path.
MAX_SCAN_INPUT_LENGTH = 256 * 1024
MAX_CANDIDATE_ATTEMPTS = 50


def _reject_constant(name: str) -> Any:
  raise ValueError(f"{name} is not JSON")


def json_parse(text: str) -> Any:
  """JSON.parse: like json.loads, but NaN/Infinity are refused as JS refuses them."""
  return json.loads(text, parse_constant=_reject_constant)


def _length_utf16(text: str) -> int:
  return len(text.encode("utf-16-le", "surrogatepass")) // 2


def extract_json_object(raw: str) -> str:
  """Models intermittently wrap a JSON answer in markdown fences or add prose around it despite a JSON-only
  instruction. Scan for balanced top-level '{'..'}' candidates (string- and escape-aware, so braces inside JSON
  string values don't end a candidate early) and return the first one JSON.parse accepts; prose braces around the
  object form unparseable candidates and are skipped. Returns the input unchanged when no candidate parses, so the
  caller's parse-failure path handles prose-only refusals."""
  if _length_utf16(raw) > MAX_SCAN_INPUT_LENGTH:
    return raw
  attempts = 0
  start = raw.find("{")
  while start != -1 and attempts < MAX_CANDIDATE_ATTEMPTS:
    attempts += 1
    depth = 0
    in_string = False
    escaped = False
    for i in range(start, len(raw)):
      ch = raw[i]
      if in_string:
        if escaped:
          escaped = False
        elif ch == "\\":
          escaped = True
        elif ch == '"':
          in_string = False
      elif ch == '"':
        in_string = True
      elif ch == "{":
        depth += 1
      elif ch == "}":
        depth -= 1
        if depth == 0:
          candidate = raw[start : i + 1]
          try:
            json_parse(candidate)
            return candidate
          except ValueError:
            break
    start = raw.find("{", start + 1)
  return raw
