"""Standard Webhooks signature verification (https://www.standardwebhooks.com/); port of
src/lib/email/standard-webhook.ts.

The secret is base64 material, presented as "v1,whsec_<base64>" or "whsec_<base64>". The signed content is
"<msg-id>.<timestamp>.<raw-body>", HMAC-SHA256 over the decoded secret, base64-encoded. The webhook-signature header
carries a space-separated list of "<version>,<signature>" entries; only symmetric v1 entries are considered.
"""

import hashlib
import hmac
import math
import re
import time

from api.common.js_json import js_to_number
from api.common.zod import js_trim

DEFAULT_TOLERANCE_SECONDS = 300

_B64 = {c: i for i, c in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/")}
_B64 |= {"-": 62, "_": 63}
# JS's \s: WhiteSpace and LineTerminator (Python's \s also takes \x1c-\x1f and \x85, and not U+FEFF).
_WHITESPACE = re.compile("[\t\n\x0b\x0c\r \xa0  -     　﻿]+")


def node_base64_decode(value: str) -> bytes:
  """`Buffer.from(value, 'base64')`: forgiving. Both alphabets are accepted, any other character is skipped,
  decoding stops at the first '=', and a trailing lone sextet is dropped. Never raises."""
  out = bytearray()
  bits = 0
  nbits = 0
  for ch in value:
    if ch == "=":
      break
    sextet = _B64.get(ch)
    if sextet is None:
      continue
    bits = (bits << 6) | sextet
    nbits += 6
    if nbits >= 8:
      nbits -= 8
      out.append((bits >> nbits) & 0xFF)
  return bytes(out)


def _decode_secret(secret: str) -> bytes:
  s = js_trim(secret)
  if s.startswith("v1,"):
    s = s[3:]
  if s.startswith("whsec_"):
    s = s[6:]
  return node_base64_decode(s)


def verify_standard_webhook_signature(
  *,
  secret: str | None,
  payload: str,
  id: str | None,  # noqa: A002 - the webhook-id header
  timestamp: str | None,
  signature: str | None,
  tolerance_seconds: float | None = None,
  now_ms: float | None = None,
) -> bool:
  """True only when the signature verifies and the timestamp is within the replay tolerance. Never raises: any
  malformed input is a failed verification."""
  if not secret or not id or not timestamp or not signature:
    return False

  ts = js_to_number(timestamp)
  if not math.isfinite(ts):
    return False
  now_seconds = (time.time() * 1000 if now_ms is None else now_ms) / 1000
  tolerance = DEFAULT_TOLERANCE_SECONDS if tolerance_seconds is None else tolerance_seconds
  if abs(now_seconds - ts) > tolerance:
    return False

  key = _decode_secret(secret)
  if len(key) == 0:
    return False

  # JS strings are UTF-16; a lone surrogate encodes as U+FFFD, as Node's update(string) does.
  text = f"{id}.{timestamp}.{payload}"
  content = text.encode("utf-16", "surrogatepass").decode("utf-16", "replace").encode("utf-8")
  expected = hmac.new(key, content, hashlib.sha256).digest()

  for part in _WHITESPACE.split(signature):
    comma = part.find(",")
    if comma == -1:
      continue
    version = part[:comma]
    candidate_base64 = part[comma + 1 :]
    if version != "v1" or not candidate_base64:
      continue
    candidate = node_base64_decode(candidate_base64)
    if len(candidate) == len(expected) and hmac.compare_digest(candidate, expected):
      return True
  return False
