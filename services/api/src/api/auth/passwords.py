"""Password facts and server-generated passwords (ports of src/lib/auth/has-password.ts and generated-password.ts).

`has_password` is server-only state: BankID signup records False (the account got a random password nobody sees),
email/password signup leaves it unset (inferred True), and POST /account/password sets it True.

The generated password must pass whatever password policy the identity provider enforces. Accounted wrote it for
GoTrue's rules (at most 72 bytes, a minimum length, one character of each required class); Auth0's policies are the
same kinds of rule (length, lowercase, uppercase, digits, special characters), so the generator stays as it was:
one character from each class, the rest from all four, shuffled.
"""

import secrets
from collections.abc import Callable, Mapping
from typing import Any

from api.auth.mfa import HasAppMetadata, _meta


def user_has_password(user: HasAppMetadata | Mapping[str, Any]) -> bool:
  """True iff the user has set a password they actually know."""
  meta = _meta(user)
  if meta.get("has_password") is True:
    return True
  if meta.get("has_password") is False:
    return False
  return meta.get("bankid_linked") is not True


# GoTrue rejected anything longer: bcrypt reads at most 72 bytes.
GOTRUE_MAX_PASSWORD_BYTES = 72

# Every character is one byte; 64 stays clear of the 72-byte ceiling instead of sitting on it.
GENERATED_PASSWORD_LENGTH = 64

# The four character sets a password policy can require; `symbols` is GoTrue's symbol class verbatim. Together they
# are the 94 printable ASCII characters other than the space.
PASSWORD_CHARACTER_CLASSES = {
  "lowercase": "abcdefghijklmnopqrstuvwxyz",
  "uppercase": "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
  "digits": "0123456789",
  "symbols": "!@#$%^&*()_+-=[]{};'\\:\"|<>?,./`~",
}

_REQUIRED_CLASSES = list(PASSWORD_CHARACTER_CLASSES.values())
_FULL_ALPHABET = "".join(_REQUIRED_CLASSES)


def generate_auth_password(random_int: Callable[[int], int] = secrets.randbelow) -> str:
  """A random password every password policy accepts. `random_int(max)` returns a uniform integer in [0, max); the
  default is a CSPRNG without modulo bias. The parameter exists for tests only."""
  chars: list[str] = [characters[random_int(len(characters))] for characters in _REQUIRED_CLASSES]
  while len(chars) < GENERATED_PASSWORD_LENGTH:
    chars.append(_FULL_ALPHABET[random_int(len(_FULL_ALPHABET))])

  # Fisher-Yates, so the guaranteed characters do not sit at known positions.
  for i in range(len(chars) - 1, 0, -1):
    j = random_int(i + 1)
    chars[i], chars[j] = chars[j], chars[i]

  return "".join(chars)
