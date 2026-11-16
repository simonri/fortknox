"""Webhook signature generation and verification (port of src/lib/webhooks/signing.ts).

Signature header (Stripe-style):

  X-Gnubok-Signature: t=<unix>,v1=<hex-HMAC-SHA256>

over the signed payload `f"{t}.{raw_body}"`. `t` (unix seconds) is inside the MAC so receivers can apply a replay
window. The same scheme is what some providers sign the webhooks we receive with (Qvalia since 2026-09), so the
inbound check lives here too: `verify_signature_header`.
"""

import hashlib
import hmac
import re
import secrets
import time
from dataclasses import dataclass
from typing import Literal

DEFAULT_SIGNATURE_TOLERANCE_SECONDS = 300
"""Industry-standard replay window for signed timestamps (Stripe, Standard Webhooks)."""

type SignatureVerificationFailure = Literal["missing_header", "malformed_header", "signature_mismatch", "timestamp_outside_tolerance"]

# The TS regexes have no u flag: \d is [0-9].
_TIMESTAMP = re.compile(r"[0-9]{1,12}")
_V1 = re.compile(r"[0-9a-fA-F]{64}")

# String.prototype.trim's whitespace (ECMAScript WhiteSpace and LineTerminator).
_JS_WHITESPACE = " \t\n\v\f\r                 　﻿"


@dataclass(frozen=True, slots=True)
class SignatureVerified:
  timestamp: int
  ok: Literal[True] = True


@dataclass(frozen=True, slots=True)
class SignatureRefused:
  reason: SignatureVerificationFailure
  ok: Literal[False] = False


type SignatureVerificationResult = SignatureVerified | SignatureRefused


def _now_seconds() -> int:
  return int(time.time())


def verify_signature_header(
  *,
  header: str | None,
  raw_body: bytes | str,
  secret: str,
  tolerance_seconds: int | None = None,
  now_seconds: int | None = None,
) -> SignatureVerificationResult:
  """Verify a `t=<unix>,v1=<hex-HMAC-SHA256>` header against the RAW request body bytes.

  - The timestamp is inside the HMAC input, and a signed `t` outside `tolerance_seconds` of now (either direction) is
    refused: replay window.
  - Every `v1` entry is tried, each compared in constant time; several entries are how a provider signs with the old
    and the new secret while a rotation overlaps.
  - The signature is checked before the timestamp, so a stale-timestamp verdict is only given to an authentic request.
  """
  if not header or not header.strip(_JS_WHITESPACE):
    return SignatureRefused("missing_header")
  if not secret:
    return SignatureRefused("signature_mismatch")

  timestamp: int | None = None
  candidates: list[bytes] = []
  for part in header.split(","):
    separator = part.find("=")
    if separator == -1:
      continue
    key = part[:separator].strip(_JS_WHITESPACE)
    value = part[separator + 1 :].strip(_JS_WHITESPACE)
    if key == "t":
      if timestamp is not None or not _TIMESTAMP.fullmatch(value):
        return SignatureRefused("malformed_header")
      timestamp = int(value)
    elif key == "v1" and _V1.fullmatch(value):
      candidates.append(bytes.fromhex(value))
  if timestamp is None or not candidates:
    return SignatureRefused("malformed_header")

  body = raw_body.encode("utf-8") if isinstance(raw_body, str) else bytes(raw_body)
  expected = hmac.new(secret.encode("utf-8"), f"{timestamp}.".encode() + body, hashlib.sha256).digest()
  # Every candidate is evaluated (no early exit), so the time taken does not say which entry matched.
  matched = False
  for candidate in candidates:
    if hmac.compare_digest(candidate, expected):
      matched = True
  if not matched:
    return SignatureRefused("signature_mismatch")

  now = now_seconds if now_seconds is not None else _now_seconds()
  tolerance = tolerance_seconds if tolerance_seconds is not None else DEFAULT_SIGNATURE_TOLERANCE_SECONDS
  if abs(now - timestamp) > tolerance:
    return SignatureRefused("timestamp_outside_tolerance")

  return SignatureVerified(timestamp)


@dataclass(frozen=True, slots=True)
class SignedHeaderParts:
  t: int
  """Unix seconds."""
  v1: str
  """Hex-encoded HMAC-SHA256(t + "." + body, secret)."""


@dataclass(frozen=True, slots=True)
class SignedPayload:
  header: str
  parts: SignedHeaderParts


def sign_payload(*, body: str, secret: str, timestamp: int | None = None) -> SignedPayload:
  """The value of the `X-Gnubok-Signature` header for an outbound delivery."""
  t = timestamp if timestamp is not None else _now_seconds()
  v1 = hmac.new(secret.encode("utf-8"), f"{t}.{body}".encode(), hashlib.sha256).hexdigest()
  return SignedPayload(header=f"t={t},v1={v1}", parts=SignedHeaderParts(t=t, v1=v1))


def generate_webhook_secret() -> str:
  """A fresh webhook secret: 32 bytes of CSPRNG output as hex (64 characters).

  Stored in plaintext in `webhooks.secret` (signing needs the original bytes on every delivery; OWASP V14.2 /
  ISO 27001 A.8.24 documented decision in the TS). Only the server reads or sets it."""
  return secrets.token_hex(32)
