"""Phone numbers of the WhatsApp channel (port of src/extensions/general/whatsapp-inbox/lib/phone-crypto.ts). Three representations:

- hash_phone: HMAC-SHA256 with a server-side pepper (WHATSAPP_PHONE_HASH_KEY), the lookup key. A plain sha256 would be brute-forceable
  over the ~10^9 phone-number space.
- encrypt_phone: AES-256-GCM (WHATSAPP_PHONE_ENCRYPTION_KEY), hex in a text column. Its key is its own, not BankID's: a self-hosted
  install without BankID must be able to run this channel.
- mask_phone: display only.
"""

import hashlib
import hmac
import re

from api.common.aes_gcm import open_aes_gcm, seal_aes_gcm
from api.settings import settings

_NON_DIGIT = re.compile(r"[^0-9]")


def normalize_phone(raw: str | None) -> str:
  """Digits only: Meta sends wa_id / from as E.164 digits without '+'."""
  return _NON_DIGIT.sub("", raw or "")


def _hash_key() -> bytes:
  key = settings.WHATSAPP_PHONE_HASH_KEY
  if not key:
    raise RuntimeError("WHATSAPP_PHONE_HASH_KEY is required for WhatsApp operations")
  return key.encode()


def _encryption_key() -> bytes:
  key = settings.WHATSAPP_PHONE_ENCRYPTION_KEY
  if not key:
    raise RuntimeError("WHATSAPP_PHONE_ENCRYPTION_KEY is required for WhatsApp operations")
  return bytes.fromhex(key)


def hash_phone(raw_phone: str) -> str:
  """Peppered lookup hash (hex). Normalized first, so '+46 70...' and '4670...' collide."""
  return hash_secret(normalize_phone(raw_phone))


def hash_secret(value: str) -> str:
  """The peppered hash of any other low-entropy secret of this channel. A link code is one of 30^6 values: a plain sha256 over a
  space that small is enumerable offline in seconds."""
  return hmac.new(_hash_key(), value.encode(), hashlib.sha256).hexdigest()


def encrypt_phone(raw_phone: str) -> str:
  """hex(iv | tag | ciphertext)."""
  return seal_aes_gcm(_encryption_key(), normalize_phone(raw_phone)).hex()


def decrypt_phone(stored: str) -> str:
  return open_aes_gcm(_encryption_key(), bytes.fromhex(stored))


def mask_phone(raw_phone: str) -> str:
  """'+46 70 *** ** 67': country code, two leading and two trailing digits. A very short input is fully starred."""
  digits = normalize_phone(raw_phone)
  if len(digits) < 8:
    return "+** *** ** **"
  return f"+{digits[:2]} {digits[2:4]} *** ** {digits[-2:]}"
