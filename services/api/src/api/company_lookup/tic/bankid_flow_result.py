"""The completed identification, carried inside the signed flow cookie (port of src/extensions/general/tic/lib/bankid-flow-result.ts).

TIC serves a completed identification (status `complete` plus `user`) at most twice per session, poll and collect combined; every later
fetch answers `collected` with no user. The same-device flow on iPhone Safari spends three (the mount probe, the "Fortsätt" poll and
/complete), so the identification the person had just made was thrown away (issue #2471). Now the first delivery is kept: /poll seals the
user into the flow cookie, and every later read opens it from there.

It is encrypted, not merely signed: the signup path stores the raw personnummer, so the raw value has to travel, and a signature alone would
put it in the clear in the cookie jar. The key is the one that protects it at rest."""

import base64
import json

from api.auth.bankid import decrypt_personal_number, encrypt_personal_number
from api.auth.session_timeout import now_ms
from api.company_lookup.tic.bankid_flow_cookie import BankIdFlowResult, BankIdFlowState
from api.company_lookup.tic.bankid_types import BankIdUser

_FIELDS = ("personalNumber", "givenName", "surname", "name")


def seal_bankid_result(user: BankIdUser, now: int | None = None) -> BankIdFlowResult:
  """Encrypt a completed identification for the flow cookie."""
  plain = {name: user[name] for name in _FIELDS if name in user}  # type: ignore[literal-required]
  sealed = encrypt_personal_number(json.dumps(plain, separators=(",", ":"), ensure_ascii=False))
  return BankIdFlowResult(enc=base64.urlsafe_b64encode(sealed).rstrip(b"=").decode(), completed_at=now_ms() if now is None else now)


def open_bankid_result(flow: BankIdFlowState) -> BankIdUser | None:
  """The identification a flow cookie carries, or None when it carries none or the ciphertext does not open (wrong key, tampered, wrong
  shape). None means "ask TIC"."""
  if flow.result is None:
    return None
  try:
    user = json.loads(decrypt_personal_number(base64.urlsafe_b64decode(flow.result.enc + "=" * (-len(flow.result.enc) % 4))))
  except Exception:
    return None
  if not isinstance(user, dict) or not user.get("personalNumber") or not all(isinstance(user.get(name), str) for name in _FIELDS):
    return None
  return BankIdUser(personalNumber=user["personalNumber"], givenName=user["givenName"], surname=user["surname"], name=user["name"])
