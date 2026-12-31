"""Port of src/extensions/general/whatsapp-inbox/__tests__/phone-crypto.test.ts."""

import re

import pytest
from api.whatsapp.phone_crypto import decrypt_phone, encrypt_phone, hash_phone, mask_phone, normalize_phone

pytestmark = pytest.mark.usefixtures("whatsapp_settings")


def test_normalizes_to_digits_only() -> None:
  assert normalize_phone("+46 70-123 45 67") == "46701234567"
  assert normalize_phone("46701234567") == "46701234567"


def test_hashes_deterministically_and_collides_across_formatting_variants() -> None:
  hashed = hash_phone("46701234567")
  assert re.fullmatch(r"[0-9a-f]{64}", hashed)
  assert hash_phone("+46 70 123 45 67") == hashed
  assert hash_phone("46701234568") != hashed


def test_changes_the_hash_when_the_pepper_changes(whatsapp_settings: pytest.MonkeyPatch) -> None:
  hashed = hash_phone("46701234567")
  whatsapp_settings.setattr("api.settings.settings.WHATSAPP_PHONE_HASH_KEY", "other-pepper")
  assert hash_phone("46701234567") != hashed


def test_raises_without_the_hash_key(whatsapp_settings: pytest.MonkeyPatch) -> None:
  whatsapp_settings.setattr("api.settings.settings.WHATSAPP_PHONE_HASH_KEY", "")
  with pytest.raises(RuntimeError, match="WHATSAPP_PHONE_HASH_KEY"):
    hash_phone("46701234567")


def test_encrypts_and_decrypts_roundtrip() -> None:
  stored = encrypt_phone("+46 70 123 45 67")
  assert re.fullmatch(r"[0-9a-f]+", stored)
  assert decrypt_phone(stored) == "46701234567"


def test_produces_a_fresh_iv_per_encryption() -> None:
  assert encrypt_phone("46701234567") != encrypt_phone("46701234567")


def test_masks_in_the_46_70_67_shape() -> None:
  assert mask_phone("46701234567") == "+46 70 *** ** 67"


def test_fully_masks_too_short_values() -> None:
  assert mask_phone("12345") == "+** *** ** **"
