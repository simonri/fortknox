"""Personnummer encryption, parsing, validation and masking (ports of src/lib/salary/personnummer.ts and
src/lib/salary/personnummer-format.ts, ported early by salary.api.01).

The stored column is AES-256-GCM ciphertext as hex: iv (12 bytes) + ciphertext + auth tag (16 bytes). The key is
scrypt(PERSONNUMMER_ENCRYPTION_KEY, 'gnubok-pnr-salt', 32); outside production a missing key falls back to the
dev-only scrypt('dev-only-key', 'gnubok-dev-salt', 32), so rows written by Accounted decrypt here byte for byte.
"""

import hashlib
import os
import re
from datetime import datetime
from functools import cache
from typing import Any

import structlog
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from api.payment_files import service as payment_files
from api.settings import Environment, settings

log = structlog.get_logger("salary/personnummer")

_IV_LENGTH = 12
_TAG_LENGTH = 16

# Registry code (api.common.error_registry) for a production deployment that never set the key. Carried on the raised
# error so the route wrapper answers with the typed 503 envelope instead of the generic INTERNAL_ERROR 500. #1996
PERSONNUMMER_ENCRYPTION_NOT_CONFIGURED = "PERSONNUMMER_ENCRYPTION_NOT_CONFIGURED"


class PersonnummerEncryptionNotConfiguredError(RuntimeError):
  code = PERSONNUMMER_ENCRYPTION_NOT_CONFIGURED


def _env_key() -> str:
  """PERSONNUMMER_ENCRYPTION_KEY: the process environment (bare or FORTKNOX_-prefixed), or the settings' env file."""
  extra = settings.model_extra or {}
  for name in ("PERSONNUMMER_ENCRYPTION_KEY", "FORTKNOX_PERSONNUMMER_ENCRYPTION_KEY"):
    value = os.environ.get(name) or extra.get(name.lower()) or extra.get(name.removeprefix("FORTKNOX_").lower())
    if value:
      return str(value)
  return ""


@cache
def _scrypt(secret: str, salt: str) -> bytes:
  # Node's scryptSync defaults: N=16384, r=8, p=1.
  return hashlib.scrypt(secret.encode("utf-8"), salt=salt.encode("utf-8"), n=16384, r=8, p=1, dklen=32)


def _encryption_key() -> bytes:
  env_key = _env_key()
  if not env_key:
    if settings.ENV == Environment.production:
      raise PersonnummerEncryptionNotConfiguredError("PERSONNUMMER_ENCRYPTION_KEY is required in production")
    # Dev-only deterministic key (NOT safe for production)
    return _scrypt("dev-only-key", "gnubok-dev-salt")
  return _scrypt(env_key, "gnubok-pnr-salt")


def encrypt_personnummer(personnummer: str) -> str:
  """Encrypt a personnummer for storage: hex iv + ciphertext + authTag."""
  key = _encryption_key()
  iv = os.urandom(_IV_LENGTH)
  sealed = AESGCM(key).encrypt(iv, personnummer.encode("utf-8"), None)
  return iv.hex() + sealed.hex()


_PLAINTEXT = re.compile(r"[0-9]{12}")
_HEX_PAIR = re.compile(r"[0-9a-fA-F]{2}")


def _node_hex(value: str) -> bytes:
  """Buffer.from(value, 'hex'): byte pairs up to the first non-hex pair (a dangling half byte is dropped)."""
  out = bytearray()
  for i in range(0, len(value) - 1, 2):
    pair = value[i : i + 2]
    if not _HEX_PAIR.fullmatch(pair):
      break
    out.append(int(pair, 16))
  return bytes(out)


def decrypt_personnummer(encrypted: str) -> str:
  """The stored personnummer back to plaintext. A raw 12-digit value (a legacy/unencrypted row) is returned as is,
  with a warning so the backfill can find it; the value is never logged. Raises on a value that does not decrypt."""
  if _PLAINTEXT.fullmatch(encrypted):
    log.warning("decryptPersonnummer received an unencrypted personnummer; returning as-is (row needs backfill)")
    return encrypted

  key = _encryption_key()
  iv = _node_hex(encrypted[: _IV_LENGTH * 2])
  auth_tag = _node_hex(encrypted[-_TAG_LENGTH * 2 :])
  ciphertext = _node_hex(encrypted[_IV_LENGTH * 2 : -_TAG_LENGTH * 2])
  if len(iv) == 0:
    raise ValueError("Invalid initialization vector")
  if len(auth_tag) != _TAG_LENGTH:
    raise ValueError(f"Invalid authentication tag length: {len(auth_tag)}")
  return AESGCM(key).decrypt(iv, ciphertext + auth_tag, None).decode("utf-8")


# ── personnummer-format.ts ──────────────────────────────────────────────────────────────────────────────────────────

_NON_DIGIT = re.compile(r"[^0-9]")


def _digits(value: str) -> str:
  return _NON_DIGIT.sub("", value)


def _js_int(value: str) -> int:
  """parseInt of a digit slice; an empty slice is NaN in JS, which every comparison below treats as false."""
  return int(value) if value else 0


def extract_last4(personnummer: str) -> str:
  """The last 4 digits of a personnummer for display."""
  return _digits(personnummer)[-4:]


def validate_personnummer(personnummer: str) -> dict[str, Any]:
  """A Swedish personnummer or samordningsnummer (12 digits, YYYYMMDDNNNN): `{"valid": True}` or
  `{"valid": False, "error": <Swedish message>}`. Format, date ranges (a samordningsnummer's day is +60) and the Luhn
  checksum over the last 10 printed digits."""
  digits = _digits(personnummer)
  if len(digits) != 12:
    return {"valid": False, "error": "Personnummer måste vara 12 siffror (ÅÅÅÅMMDDNNNN)"}

  year = int(digits[0:4])
  month = int(digits[4:6])
  day = int(digits[6:8])

  if year < 1900 or year > 2100:
    return {"valid": False, "error": "Ogiltigt år"}
  if month < 1 or month > 12:
    return {"valid": False, "error": "Ogiltig månad"}
  birth_day = day - 60 if day > 60 else day
  if birth_day < 1 or birth_day > 31:
    return {"valid": False, "error": "Ogiltig dag"}

  if not payment_files.luhn_validate(digits[2:]):
    return {"valid": False, "error": "Personnumrets kontrollsiffra stämmer inte. Kontrollera alla 12 siffror."}

  return {"valid": True}


def extract_birth_date(personnummer: str) -> dict[str, int]:
  """The birth date of a 12-digit personnummer or samordningsnummer; the day is always the real calendar day."""
  digits = _digits(personnummer)
  printed_day = _js_int(digits[6:8])
  return {"year": _js_int(digits[0:4]), "month": _js_int(digits[4:6]), "day": printed_day - 60 if printed_day > 60 else printed_day}


def calculate_age(personnummer: str, at_date: str) -> int:
  """Age at a given date (YYYY-MM-DD)."""
  birth = extract_birth_date(personnummer)
  ref_year, ref_month, ref_day = (int(p) for p in at_date.split("-")[:3])
  age = ref_year - birth["year"]
  if ref_month < birth["month"] or (ref_month == birth["month"] and ref_day < birth["day"]):
    age -= 1
  return age


def calculate_age_at_year_start(personnummer: str, year: int) -> int:
  """Age tier for "vid årets ingång fyllt X" rules: the age attained by December 31 of the prior year."""
  return year - 1 - extract_birth_date(personnummer)["year"]


def mask_personnummer(personnummer: str) -> str:
  """YYYYMMDD-XXXX (birthdate visible, suffix hidden)."""
  return f"{_digits(personnummer)[0:8]}-XXXX"


def format_personnummer(personnummer: str) -> str:
  """YYYYMMDD-NNNN."""
  digits = _digits(personnummer)
  return f"{digits[0:8]}-{digits[8:]}"


def expand_personnummer_to_12(value: str, now: datetime | None = None) -> str | None:
  """A 10- or 12-digit personnummer (optional -/+ separator) as 12 digits, the century of a 10-digit value inferred
  the Skatteverket way ('+' adds a further hundred years); None when the input has neither shape."""
  now = now or datetime.now()
  trimmed = value.strip()
  digits = _digits(trimmed)
  if len(digits) == 12:
    return digits
  if len(digits) != 10:
    return None
  yy = int(digits[0:2])
  month = int(digits[2:4])
  day = int(digits[4:6])
  birth_day = day - 60 if day > 60 else day
  today = now.year * 10000 + now.month * 100 + now.day
  year = (now.year // 100) * 100 + yy
  if year * 10000 + month * 100 + birth_day > today:
    year -= 100
  if "+" in trimmed:
    year -= 100
  return f"{year}{digits[2:]}"


def mask_employee_for_response(employee: dict[str, Any]) -> dict[str, Any]:
  """A raw employees row for a JSON response: the ciphertext and personnummer_last4 dropped (mask + last4 would
  reassemble the full personnummer), the display form under the read-only `personnummer_masked` key."""
  rest = {k: v for k, v in employee.items() if k not in ("personnummer", "personnummer_last4")}
  return {**rest, "personnummer_masked": mask_personnummer(decrypt_personnummer(employee["personnummer"]))}
