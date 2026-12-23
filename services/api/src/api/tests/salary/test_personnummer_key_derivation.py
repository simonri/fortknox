"""Port of src/lib/salary/__tests__/personnummer-key-derivation.test.ts (3 cases, crm#2151): scrypt is slow on purpose,
so the key is derived once per secret, not once per value; a changed secret is derived anew."""

import hashlib
from typing import Any

import pytest
from api.salary import personnummer
from api.salary.personnummer import decrypt_personnummer, encrypt_personnummer
from cryptography.exceptions import InvalidTag

PNR = "199001019802"


@pytest.fixture
def derivations(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
  """The secrets scrypt ran on, from an empty key cache."""
  calls: list[bytes] = []
  real = hashlib.scrypt

  def counted(secret: bytes, **kwargs: Any) -> bytes:
    calls.append(secret)
    return real(secret, **kwargs)

  personnummer._scrypt.cache_clear()
  monkeypatch.setattr(hashlib, "scrypt", counted)
  return calls


class TestPersonnummerKeyDerivation:
  def test_derives_the_key_once_for_a_whole_register_of_values(self, monkeypatch: pytest.MonkeyPatch, derivations: list[bytes]) -> None:
    monkeypatch.setenv("PERSONNUMMER_ENCRYPTION_KEY", "register-key")
    sealed = [encrypt_personnummer(PNR) for _ in range(200)]
    assert {decrypt_personnummer(value) for value in sealed} == {PNR}
    assert derivations == [b"register-key"]

  def test_derives_a_new_key_when_the_secret_changes_and_never_opens_a_value_with_the_old_one(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PERSONNUMMER_ENCRYPTION_KEY", "first-key")
    sealed_first = encrypt_personnummer(PNR)

    monkeypatch.setenv("PERSONNUMMER_ENCRYPTION_KEY", "second-key")
    assert decrypt_personnummer(encrypt_personnummer(PNR)) == PNR
    # AES-GCM refuses a value sealed under another key.
    with pytest.raises(InvalidTag):
      decrypt_personnummer(sealed_first)

    monkeypatch.setenv("PERSONNUMMER_ENCRYPTION_KEY", "first-key")
    assert decrypt_personnummer(sealed_first) == PNR

  def test_keeps_the_dev_key_apart_from_a_configured_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(personnummer, "_env_key", lambda: "")
    sealed_dev = encrypt_personnummer(PNR)
    # Same secret text, other salt: the configured key is not the dev key.
    monkeypatch.setattr(personnummer, "_env_key", lambda: "dev-only-key")
    with pytest.raises(InvalidTag):
      decrypt_personnummer(sealed_dev)
