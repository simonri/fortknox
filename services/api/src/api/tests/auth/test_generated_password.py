"""Accounted's src/lib/auth/__tests__/generated-password.test.ts against api.auth.passwords (same scenarios, same
expected values). GoTrue's checks are the test's own copy, as in the TS."""

import random
import secrets

import pytest
from api.auth import passwords
from api.auth.passwords import GENERATED_PASSWORD_LENGTH, GOTRUE_MAX_PASSWORD_BYTES, PASSWORD_CHARACTER_CLASSES, generate_auth_password

GOTRUE_PRESETS = {
  "letters_digits": "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ:0123456789",
  "lower_upper_letters_digits": "abcdefghijklmnopqrstuvwxyz:ABCDEFGHIJKLMNOPQRSTUVWXYZ:0123456789",
  "lower_upper_letters_digits_symbols": "abcdefghijklmnopqrstuvwxyz:ABCDEFGHIJKLMNOPQRSTUVWXYZ:0123456789:!@#$%^&*()_+-=[]{};'\\\\:\"|<>?,./`~",
}

GOTRUE_SYMBOLS = "!@#$%^&*()_+-=[]{};'\\:\"|<>?,./`~"

DRAWS = 5000


def decode_required_characters(value: str) -> list[str]:
  """GoTrue's PasswordRequiredCharacters.Decode: ':'-separated, a set ending in a backslash escapes the separator."""
  parts = value.split(":")
  for i in range(len(parts) - 1):
    part = parts[i]
    if part == "":
      continue
    if part[-1] == "\\":
      parts[i] = part[:-1] + ":" + parts[i + 1]
      parts[i + 1] = ""
  return [part for part in parts if part != ""]


def gotrue_accepts(password: str, required_characters: str, min_length: int) -> bool:
  size = len(password.encode())
  if size > 72 or size < min_length:
    return False
  return all(any(ch in chars for ch in password) for chars in decode_required_characters(required_characters))


def _class_of(ch: str) -> str:
  return next((name for name, chars in PASSWORD_CHARACTER_CLASSES.items() if ch in chars), "none")


class TestGenerateAuthPassword:
  def test_decodes_the_symbol_preset_the_way_gotrue_does(self) -> None:
    sets = decode_required_characters(GOTRUE_PRESETS["lower_upper_letters_digits_symbols"])
    assert len(sets) == 4
    assert sets[3] == GOTRUE_SYMBOLS
    assert len(GOTRUE_SYMBOLS) == 32

  def test_contains_a_lowercase_an_uppercase_a_digit_and_a_gotrue_symbol_on_every_draw(self) -> None:
    for _ in range(DRAWS):
      password = generate_auth_password()
      assert any(c.islower() for c in password)
      assert any(c.isupper() for c in password)
      assert any(c.isdigit() for c in password)
      assert any(c in GOTRUE_SYMBOLS for c in password)

  def test_is_accepted_by_every_supabase_password_preset(self) -> None:
    for _ in range(DRAWS):
      password = generate_auth_password()
      for preset in GOTRUE_PRESETS.values():
        assert gotrue_accepts(password, preset, 64)

  def test_is_64_single_byte_characters_strictly_under_the_72_byte_limit(self) -> None:
    assert GOTRUE_MAX_PASSWORD_BYTES == 72
    assert GENERATED_PASSWORD_LENGTH == 64
    assert GENERATED_PASSWORD_LENGTH < GOTRUE_MAX_PASSWORD_BYTES
    for _ in range(DRAWS):
      password = generate_auth_password()
      assert len(password) == GENERATED_PASSWORD_LENGTH
      assert len(password.encode()) == GENERATED_PASSWORD_LENGTH
      assert all(0x21 <= ord(c) <= 0x7E for c in password)

  def test_exposes_exactly_the_four_classes_and_nothing_outside_them(self) -> None:
    assert PASSWORD_CHARACTER_CLASSES["lowercase"] == "abcdefghijklmnopqrstuvwxyz"
    assert PASSWORD_CHARACTER_CLASSES["uppercase"] == "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    assert PASSWORD_CHARACTER_CLASSES["digits"] == "0123456789"
    assert PASSWORD_CHARACTER_CLASSES["symbols"] == GOTRUE_SYMBOLS
    every = "".join(PASSWORD_CHARACTER_CLASSES.values())
    assert len(set(every)) == len(every)
    assert len(every) == 94

  def test_satisfies_every_class_by_construction_for_adversarial_random_sources(self) -> None:
    for source in (lambda _max: 0, lambda max_: max_ - 1, lambda max_: max_ // 2):
      password = generate_auth_password(source)
      assert len(password) == GENERATED_PASSWORD_LENGTH
      for preset in GOTRUE_PRESETS.values():
        assert gotrue_accepts(password, preset, 64)

  def test_takes_every_random_choice_as_an_unbiased_bounded_integer(self) -> None:
    maxes: list[int] = []

    def source(max_: int) -> int:
      maxes.append(max_)
      return secrets.randbelow(max_)

    assert len(generate_auth_password(source)) == GENERATED_PASSWORD_LENGTH
    fillers = GENERATED_PASSWORD_LENGTH - 4
    shuffle_bounds = [GENERATED_PASSWORD_LENGTH - step for step in range(GENERATED_PASSWORD_LENGTH - 1)]
    assert maxes == [26, 26, 10, 32, *([94] * fillers), *shuffle_bounds]

  def test_draws_from_the_csprng_by_default_and_never_from_random(self, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"random": 0}

    def forbidden(*_: object) -> float:
      calls["random"] += 1
      return 0.0

    monkeypatch.setattr(random, "random", forbidden)
    monkeypatch.setattr(random, "randrange", forbidden)
    generate_auth_password()
    assert calls["random"] == 0
    # The default source is the CSPRNG's bounded integer (crypto.randomInt's counterpart).
    assert passwords.generate_auth_password.__defaults__ == (secrets.randbelow,)

  def test_does_not_park_the_guaranteed_characters_at_fixed_positions(self) -> None:
    first: set[str] = set()
    last: set[str] = set()
    for _ in range(2000):
      password = generate_auth_password()
      first.add(_class_of(password[0]))
      last.add(_class_of(password[-1]))
    assert sorted(first) == ["digits", "lowercase", "symbols", "uppercase"]
    assert sorted(last) == ["digits", "lowercase", "symbols", "uppercase"]

  def test_uses_the_whole_alphabet_and_never_repeats_a_password(self) -> None:
    seen: set[str] = set()
    characters: set[str] = set()
    for _ in range(2000):
      password = generate_auth_password()
      seen.add(password)
      characters.update(password)
    assert len(seen) == 2000
    assert len(characters) == 94
