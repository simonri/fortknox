"""Server-held state for an in-flight BankID flow (port of src/extensions/general/tic/lib/bankid-flow-cookie.ts).

A TIC session id is an unauthenticated bearer credential: whoever holds one can poll it for the holder's personnummer or complete it into a
login. So it never leaves the server except inside this cookie, which the browser attaches to the BankID endpoints and nothing else reads:

- HttpOnly: script cannot read it, so XSS cannot steal a session.
- signed: script cannot forge one. It does not stop a script from planting a cookie the server minted; the protection against that login
  fixation is the client refusing to consume a flow this tab did not start without a confirmation (BankIdAuth's resume handling).
- __Host-: forbids Domain and forces Path=/, which leaves exactly one possible (name, domain, path). Without it a script could plant the
  same name at a longer path, which the browser sends first and the server's deletion cannot reach.
- SameSite=Lax: the BankID app returns the user by a top-level navigation from outside the site; Strict would drop the cookie there.
- a short Max-Age: a BankID order is good for about 3 minutes, and an abandoned flow should not outlive it by much.

Cookies are shared by every tab of the origin, so whichever tab BankID returns the user to polls and continues. `mode` is pinned at /start
and read back at /complete: a 'link' session can never be completed as a 'login'.
"""

import base64
import hashlib
import hmac
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final, Literal, TypeGuard

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from starlette.datastructures import Headers
from starlette.responses import Response

from api.auth.session_timeout import now_ms
from api.common.content_disposition import decode_uri_component

type BankIdFlowMode = Literal["login", "signup", "link"]

BANKID_FLOW_COOKIE: Final = "__Host-accounted-bankid-flow"

# Binds one browser tab to the flow it started or explicitly resumed. Not a secret: the signed cookie remains the credential, this only
# stops a stale tab from acting on a newer flow that replaced the shared cookie.
BANKID_FLOW_ID_HEADER: Final = "x-bankid-flow-id"

# How long a fresh order may be resumed: the order's 3 minutes, the app switch and a slow return.
FLOW_WINDOW_SECONDS: Final = 300
# Replaces the window above once the identification has happened: the signup flow then asks for an e-mail.
FLOW_VERIFIED_WINDOW_SECONDS: Final = 900
_MAX_WINDOW_MS = FLOW_VERIFIED_WINDOW_SECONDS * 1000
# Ceiling on a whole flow, measured from /start: polling cannot keep an identification resumable for ever.
MAX_TOTAL_LIFE_SECONDS: Final = FLOW_WINDOW_SECONDS + FLOW_VERIFIED_WINDOW_SECONDS
_MAX_TOTAL_LIFE_MS = MAX_TOTAL_LIFE_SECONDS * 1000

_SIGNING_CONTEXT = "accounted-bankid-flow-v1:"
# A sealed user is a few hundred bytes; anything past this is not a result this server produced.
_MAX_RESULT_ENC_LENGTH = 2048
_BASE64URL = re.compile(r"[A-Za-z0-9_-]+", re.ASCII)


@dataclass(frozen=True, slots=True)
class BankIdFlowResult:
  # AES-256-GCM ciphertext of the BankIdUser JSON, base64url.
  enc: str = field(repr=False)
  # When the identification was first observed complete (ms since epoch).
  completed_at: int | float


@dataclass(frozen=True, slots=True)
class BankIdFlowState:
  session_id: str = field(repr=False)
  # Random, non-secret tab binding.
  flow_id: str
  mode: BankIdFlowMode
  # When /start opened this flow: the origin of the total life.
  started_at: int | float
  # Absolute expiry, enforced here; the browser's Max-Age only mirrors it.
  expires_at: int | float
  # Who opened a `link` flow: /bankid/link binds a personnummer to whoever is signed in when it runs, so an unowned flow left in a shared
  # browser would bind the first person's identity to the next person's account. None for login and signup, which have no user yet.
  user_id: str | None = None
  # The completed identification, sealed by /poll the first time TIC reported it (bankid_flow_result).
  result: BankIdFlowResult | None = None


def is_bankid_flow_mode(value: Any) -> TypeGuard[BankIdFlowMode]:
  return value in ("login", "signup", "link") if isinstance(value, str) else False


def _settings_env() -> dict[str, str]:
  from api.settings import settings

  return {"BANKID_ENCRYPTION_KEY": settings.BANKID_ENCRYPTION_KEY, "SESSION_TIMEOUT_SECRET": settings.SESSION_TIMEOUT_SECRET}


def _signing_secret(env: Mapping[str, str | None]) -> str:
  """Raises without one: a flow that cannot be bound to the browser that started it must not run at all."""
  for name in ("BANKID_ENCRYPTION_KEY", "SESSION_TIMEOUT_SECRET"):
    secret = (env.get(name) or "").strip()
    if secret:
      return secret
  raise ValueError("BankID flow cookie requires BANKID_ENCRYPTION_KEY or SESSION_TIMEOUT_SECRET")


def _signature(payload: str, env: Mapping[str, str | None]) -> bytes:
  # HKDF-derived with a purpose-bound info string, never the raw secret: the same key also encrypts personnummer at rest.
  secret = _signing_secret(env).encode()
  key = HKDF(algorithm=hashes.SHA256(), length=32, salt=bytes(32), info=_SIGNING_CONTEXT.encode()).derive(secret)
  return hmac.new(key, f"{_SIGNING_CONTEXT}{payload}".encode(), hashlib.sha256).digest()


def _to_base64url(data: bytes) -> str:
  return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _from_base64url(value: str) -> bytes | None:
  try:
    return base64.b64decode(value.replace("-", "+").replace("_", "/") + "=" * (-len(value) % 4), validate=True)
  except ValueError:
    return None


def _to_wire(state: BankIdFlowState) -> dict[str, Any]:
  wire: dict[str, Any] = {"version": 1, "sessionId": state.session_id, "flowId": state.flow_id, "mode": state.mode}
  if state.user_id is not None:
    wire["userId"] = state.user_id
  wire |= {"startedAt": state.started_at, "expiresAt": state.expires_at}
  if state.result is not None:
    wire["result"] = {"enc": state.result.enc, "completedAt": state.result.completed_at}
  return wire


def sign_bankid_flow(state: BankIdFlowState, env: Mapping[str, str | None] | None = None) -> str:
  payload = _to_base64url(json.dumps(_to_wire(state), separators=(",", ":"), ensure_ascii=False).encode())
  return f"{payload}.{_to_base64url(_signature(payload, _settings_env() if env is None else env))}"


def _text(value: Any) -> TypeGuard[str]:
  return isinstance(value, str) and value != ""


def _finite(value: Any) -> TypeGuard[int | float]:
  return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def _flow_result(value: Any) -> BankIdFlowResult | None:
  if not isinstance(value, dict):
    return None
  enc, completed_at = value.get("enc"), value.get("completedAt")
  if not _text(enc) or len(enc) > _MAX_RESULT_ENC_LENGTH or not _BASE64URL.fullmatch(enc) or not _finite(completed_at):
    return None
  return BankIdFlowResult(enc=enc, completed_at=completed_at)


def verify_bankid_flow(value: str | None, env: Mapping[str, str | None] | None = None, now: int | None = None) -> BankIdFlowState | None:
  """The flow a cookie carries, or None for anything this server did not mint or no longer considers live: a bad signature, a wrong shape,
  an unknown mode, an unowned `link` flow, a start in the future, an expiry that is past or further out than the longest window, or a whole
  flow older than MAX_TOTAL_LIFE. Expiry is checked here because the browser's Max-Age is the client's."""
  parts = value.split(".") if value else []
  if len(parts) != 2 or not parts[0] or not parts[1]:
    return None
  payload, signature = parts
  signature_bytes = _from_base64url(signature)
  if not signature_bytes:
    return None
  try:
    if not hmac.compare_digest(_signature(payload, _settings_env() if env is None else env), signature_bytes):
      return None
  except ValueError:
    return None

  decoded = _from_base64url(payload)
  if not decoded:
    return None
  try:
    state = json.loads(decoded.decode(errors="replace"))
  except ValueError:
    return None
  if not isinstance(state, dict) or state.get("version") != 1 or isinstance(state.get("version"), bool):
    return None

  current = now_ms() if now is None else now
  session_id, flow_id, mode, user_id = state.get("sessionId"), state.get("flowId"), state.get("mode"), state.get("userId")
  started_at, expires_at = state.get("startedAt"), state.get("expiresAt")
  if not _text(session_id) or not _text(flow_id) or not is_bankid_flow_mode(mode):
    return None
  if ("userId" in state and not _text(user_id)) or (mode == "link" and not user_id):
    return None
  if not _finite(started_at) or started_at > current:
    return None
  if not _finite(expires_at) or current > expires_at or expires_at - current > _MAX_WINDOW_MS:
    return None
  if current - started_at > _MAX_TOTAL_LIFE_MS:
    return None
  result = _flow_result(state["result"]) if "result" in state else None
  if "result" in state and result is None:
    return None
  return BankIdFlowState(session_id=session_id, flow_id=flow_id, mode=mode, started_at=started_at, expires_at=expires_at, user_id=user_id, result=result)


def _set_cookie(response: Response, value: str, max_age: int) -> None:
  # __Host- requires Secure, Path=/ and no Domain, or the browser refuses the cookie. Secure is unconditional: BankID never runs on a
  # self-hosted plain-http deployment (is_bankid_enabled).
  response.set_cookie(BANKID_FLOW_COOKIE, value, max_age=max_age, path="/", secure=True, httponly=True, samesite="lax")


def set_bankid_flow_cookies(response: Response, state: BankIdFlowState, env: Mapping[str, str | None] | None = None, now: int | None = None) -> None:
  """Attach a flow to the response, replacing any flow already there. Max-Age mirrors the signed expiry."""
  current = now_ms() if now is None else now
  _set_cookie(response, sign_bankid_flow(state, env), max(1, math.ceil((state.expires_at - current) / 1000)))


def clear_bankid_flow_cookies(response: Response) -> None:
  """End the flow. Called on every terminal outcome; the attributes are the ones it was set with, or the real cookie would stay."""
  _set_cookie(response, "", 0)


def read_bankid_flow(headers: Headers, env: Mapping[str, str | None] | None = None) -> BankIdFlowState | None:
  """The verified flow of an incoming request. Two cookies of this name are no flow: `__Host-` should make that impossible, and picking a
  winner would let a planted duplicate be used instead of the real one."""
  header = headers.get("cookie")
  if not header:
    return None
  values: list[str] = []
  for part in header.split(";"):
    name, separator, raw = part.partition("=")
    if not separator or name.strip() != BANKID_FLOW_COOKIE:
      continue
    try:
      values.append(decode_uri_component(raw.strip()))
    except ValueError:
      return None
  return verify_bankid_flow(values[0], env) if len(values) == 1 else None
