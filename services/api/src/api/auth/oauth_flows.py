"""Server-side state for a browser-driven OAuth flow that must finish on the origin it started from, for the user who
started it (port of src/lib/auth/oauth-flows.ts, table oauth_flows; ported early by auth.api.01 from auth.api.02).

The `state` handed to the provider is the row id: a random token that encodes nothing. The row records who started
the flow (user + company), where (the validated app or brand origin), and what the token exchange must repeat
(redirect URI, PKCE verifier, connector state).

Hosted, the provider redirects to a registered callback host that carries no app session. The callback there
consumes the state (hop 1), stashes the provider's code or error encrypted on the row under a separate handoff id,
and redirects to the recorded origin. The callback on that origin consumes the handoff (hop 2) and binds the
completion to the initiating user before exchanging the code.

Every consume is a single UPDATE or DELETE whose WHERE clause is the whole check: a replayed or concurrent callback
loses the row-lock race and gets None, with no read-then-write window. Every failure mode (unknown, forged, expired,
consumed, wrong origin, unreadable ciphertext) is the same None: the callbacks are unauthenticated and must not be an
oracle. Only after a refusal, the inspect functions say which check it was, for the log and for recognising a second
delivery of a flow that already finished. Claiming the handoff leaves a spent row behind: the flow's identity with no
secret, which no consume can match again. The rows are read and written with plain SQL: the callbacks run without a
company context.
"""

import json
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from api.auth.oauth_flow_crypto import decrypt_oauth_flow_value, encrypt_oauth_flow_value
from api.common.whatwg_url import url_origin
from api.companies import service as companies_service

log = structlog.get_logger("auth/oauth-flows")

type OAuthFlowKind = Literal["skatteverket"]


@dataclass(frozen=True, slots=True)
class OAuthFlow:
  id: str
  kind: OAuthFlowKind
  company_id: str
  user_id: str
  origin: str
  redirect_uri: str
  code_verifier: str | None
  connector_state: str | None
  return_to: str | None


@dataclass(frozen=True, slots=True)
class OAuthFlowHandoff(OAuthFlow):
  provider_code: str | None = None
  provider_error: str | None = None


@dataclass(frozen=True, slots=True)
class OAuthFlowIdentity:
  """Who a flow belongs to and where it must finish, without consuming it."""

  user_id: str
  company_id: str
  origin: str


# How long an authorize URL stays completable.
OAUTH_FLOW_TTL_SECONDS = 10 * 60
# How long hop 1's stash stays claimable by hop 2: long enough for the initiator to sign in again.
OAUTH_FLOW_HANDOFF_TTL_SECONDS = 5 * 60

FLOW_COLUMNS = "id, kind, company_id, user_id, origin, redirect_uri, code_verifier, connector_state, return_to"


def new_oauth_flow_id() -> str:
  """randomBytes(32).toString('base64url'): 43 characters."""
  return secrets.token_urlsafe(32)


def _verifier_context(row_id: str, user_id: str, origin: str) -> str:
  return json.dumps([row_id, user_id, origin, "code_verifier"], separators=(",", ":"), ensure_ascii=False)


def _handoff_context(row_id: str, handoff_id: str, user_id: str, origin: str, column: str) -> str:
  return json.dumps([row_id, handoff_id, user_id, origin, column], separators=(",", ":"), ensure_ascii=False)


def _row_to_flow(row: dict) -> OAuthFlow:
  user_id = str(row["user_id"])
  return OAuthFlow(
    id=row["id"],
    kind=row["kind"],
    company_id=str(row["company_id"]),
    user_id=user_id,
    origin=row["origin"],
    redirect_uri=row["redirect_uri"],
    code_verifier=(
      None if row["code_verifier"] is None else decrypt_oauth_flow_value(row["code_verifier"], _verifier_context(row["id"], user_id, row["origin"]))
    ),
    connector_state=row["connector_state"],
    return_to=row["return_to"],
  )


_TRAILING_DOT = re.compile(r"\.$")
_DOT_BEFORE_PORT = re.compile(r"\.(?=:\d+$)")


def _normalize_host(host: str) -> str:
  return _DOT_BEFORE_PORT.sub("", _TRAILING_DOT.sub("", host.strip().lower()))


def _url_host(origin: str | None) -> str | None:
  """`new URL(x).host` (hostname plus a non-default port), or None where `new URL(x)` throws."""
  if origin is None:
    return None
  serialized = url_origin(origin)
  if serialized is None or "://" not in serialized:
    return None
  return serialized.split("://", 1)[1]


def _server_host(request: Request) -> str:
  """The host of the URL the server reconstructed without the Host header (Next's request.url): the address the
  request reached, its port left out when it is the scheme's default."""
  server = request.scope.get("server")
  if not server:
    return request.url.netloc
  host, port = server[0], server[1]
  default = 443 if request.url.scheme in ("https", "wss") else 80
  return host if port in (None, default) else f"{host}:{port}"


def request_host(request: Request) -> str:
  """The host the browser addressed, from the Host header rather than the reconstructed URL. Only the host: the
  scheme must never decide whether two hops are on the same origin. Anything that is not a bare host falls back to
  the URL."""
  url_host = _server_host(request)
  host = request.headers.get("host") or url_host
  candidate = _url_host(f"https://{host}")
  # new URL(`https://${host}`) with a pathname other than '/', a query, a hash or userinfo is not a bare host.
  if candidate is None or candidate != host.lower() or any(ch in host for ch in "/?#\\@"):
    return _normalize_host(url_host)
  return _normalize_host(candidate)


def request_matches_origin(request: Request, origin: str) -> bool:
  """Whether the request was addressed to the host of `origin`."""
  return request_host(request) == _normalize_host(_url_host(origin) or "")


def _app_origin(request: Request) -> str:
  from api.settings import settings

  return url_origin(settings.FRONTEND_BASE_URL or str(request.url)) or str(request.url)


async def resolve_oauth_origin(request: Request) -> str:
  """The origin a flow started on (or, on hop 2, arrived on), validated: the app origin, or an HTTPS brand domain
  that resolves in the brands table. Decided by host alone with the scheme from configuration; anything else (an
  unknown host, a non-default port) is the app origin, so a forged Host header never hands a code to a stranger."""
  app_origin = _app_origin(request)
  host = request_host(request)
  if host == _normalize_host(_url_host(app_origin) or ""):
    return app_origin
  if ":" in host:
    return app_origin
  brand = await companies_service.resolve_brand_by_host(host)
  return f"https://{host}" if brand and _normalize_host(_url_host(f"https://{brand.domain}") or "") == host else app_origin


async def create_oauth_flow(
  session: AsyncSession,
  *,
  id: str,  # noqa: A002 (CreateOAuthFlowInput.id)
  kind: OAuthFlowKind,
  company_id: str,
  user_id: str,
  origin: str,
  redirect_uri: str,
  code_verifier: str | None = None,
  connector_state: str | None = None,
  return_to: str | None = None,
  ttl_seconds: int | None = None,
) -> None:
  """Insert the flow row. `id` is the state the caller sends to the provider."""
  ttl = OAUTH_FLOW_TTL_SECONDS if ttl_seconds is None else ttl_seconds
  try:
    async with session.begin_nested():
      await session.execute(
        text("""
          INSERT INTO oauth_flows (id, kind, company_id, user_id, origin, redirect_uri, code_verifier, connector_state, return_to, expires_at)
          VALUES (:id, :kind, :company_id, :user_id, :origin, :redirect_uri, :code_verifier, :connector_state, :return_to, :expires_at)
        """),
        {
          "id": id,
          "kind": kind,
          "company_id": company_id,
          "user_id": user_id,
          "origin": origin,
          "redirect_uri": redirect_uri,
          "code_verifier": None if code_verifier is None else encrypt_oauth_flow_value(code_verifier, _verifier_context(id, user_id, origin)),
          "connector_state": connector_state,
          "return_to": return_to,
          "expires_at": datetime.now(UTC) + timedelta(seconds=ttl),
        },
      )
  except Exception as e:
    raise RuntimeError(f"Failed to create OAuth flow: {e}") from e


async def _identity(session: AsyncSession, sql: str, params: dict) -> OAuthFlowIdentity | None:
  try:
    row = (await session.execute(text(sql), params)).mappings().one_or_none()
  except Exception:
    return None
  if row is None:
    return None
  return OAuthFlowIdentity(user_id=str(row["user_id"]), company_id=str(row["company_id"]), origin=row["origin"])


async def peek_oauth_flow_state(session: AsyncSession, state: str, kind: OAuthFlowKind) -> OAuthFlowIdentity | None:
  """A live state's identity without consuming it, so the callback can bind the completing browser to the initiator
  before the one-shot state is spent. Never trusted for anything but that identity check."""
  return await _identity(
    session,
    "SELECT user_id, company_id, origin FROM oauth_flows WHERE id = :id AND kind = :kind AND used_at IS NULL AND expires_at > now()",
    {"id": state, "kind": kind},
  )


async def peek_oauth_flow_handoff(session: AsyncSession, handoff_id: str, origin: str, kind: OAuthFlowKind) -> OAuthFlowIdentity | None:
  """Same as peek_oauth_flow_state, for a live handoff bound to `origin`."""
  return await _identity(
    session,
    "SELECT user_id, company_id, origin FROM oauth_flows WHERE handoff_id = :h AND origin = :origin AND kind = :kind AND handoff_expires_at > now()",
    {"h": handoff_id, "origin": origin, "kind": kind},
  )


@dataclass(frozen=True, slots=True)
class UsedOAuthFlow(OAuthFlowIdentity):
  """A flow whose state was consumed and has not expired: who, where, and when (epoch ms, database clock)."""

  id: str
  return_to: str | None
  started_at: int
  used_at: int


@dataclass(frozen=True, slots=True)
class OAuthFlowStateInspection:
  """What a state row says after a peek or consume refused it. `live` means the row is unconsumed and unexpired, so
  the refusal was not about the state (a failed read); `lookup_failed` means this read failed too."""

  status: Literal["used", "unknown", "expired", "live", "lookup_failed"]
  flow: UsedOAuthFlow | None = None


def _epoch_ms(value: datetime) -> int:
  return int(value.timestamp() * 1000)


async def inspect_oauth_flow_state(session: AsyncSession, state: str, kind: OAuthFlowKind) -> OAuthFlowStateInspection:
  """Read a state row with no liveness filter, to tell a refusal apart: never there (or purged), past its expiry
  (used or not), consumed, or still live. Never a gate: it consumes nothing. A consumed flow comes back with its
  identity so the callback can recognise a second delivery of a flow that already finished."""
  try:
    async with session.begin_nested():
      row = (
        await session.execute(
          text("SELECT id, company_id, user_id, origin, return_to, created_at, expires_at, used_at FROM oauth_flows WHERE id = :id AND kind = :kind"),
          {"id": state, "kind": kind},
        )
      ).one_or_none()
  except Exception:
    return OAuthFlowStateInspection("lookup_failed")
  if row is None:
    return OAuthFlowStateInspection("unknown")
  if row.expires_at <= datetime.now(UTC):
    return OAuthFlowStateInspection("expired")
  if row.used_at is None:
    return OAuthFlowStateInspection("live")
  return OAuthFlowStateInspection(
    "used",
    UsedOAuthFlow(
      user_id=str(row.user_id),
      company_id=str(row.company_id),
      origin=row.origin,
      id=row.id,
      return_to=row.return_to,
      started_at=_epoch_ms(row.created_at),
      used_at=_epoch_ms(row.used_at),
    ),
  )


# Why a handoff was refused, for the log. A claimed handoff is gone (the claim removes it), so it reads as unknown.
type OAuthFlowHandoffRefusal = Literal["handoff_unknown", "handoff_expired", "handoff_wrong_origin", "lookup_failed"]


async def inspect_oauth_flow_handoff(session: AsyncSession, handoff_id: str, origin: str, kind: OAuthFlowKind) -> OAuthFlowHandoffRefusal:
  """Same as inspect_oauth_flow_state, for a handoff refused on `origin`. Never a gate."""
  try:
    async with session.begin_nested():
      row = (
        await session.execute(
          text("SELECT origin, handoff_expires_at FROM oauth_flows WHERE handoff_id = :h AND kind = :kind"), {"h": handoff_id, "kind": kind}
        )
      ).one_or_none()
  except Exception:
    return "lookup_failed"
  if row is None:
    return "handoff_unknown"
  if row.handoff_expires_at <= datetime.now(UTC):
    return "handoff_expired"
  if row.origin != origin:
    return "handoff_wrong_origin"
  # Live and on this origin: the refusal was a failed read, not the handoff.
  return "lookup_failed"


async def consume_oauth_flow_state(session: AsyncSession, state: str, kind: OAuthFlowKind) -> OAuthFlow | None:
  """Consume the state once: the UPDATE's WHERE clause is the entire check (unconsumed, unexpired, of the expected
  kind). None for every failure."""
  try:
    row = (
      (
        await session.execute(
          text(f"""
            UPDATE oauth_flows SET used_at = now()
             WHERE id = :id AND kind = :kind AND used_at IS NULL AND expires_at > now()
            RETURNING {FLOW_COLUMNS}
          """),
          {"id": state, "kind": kind},
        )
      )
      .mappings()
      .one_or_none()
    )
  except Exception:
    return None
  if row is None:
    return None
  try:
    return _row_to_flow(dict(row))
  except Exception:
    return None


async def mint_oauth_flow_handoff(session: AsyncSession, flow: OAuthFlow, *, provider_code: str | None = None, provider_error: str | None = None) -> str:
  """Hop 1: stash the provider's result on the consumed row under a fresh handoff id, encrypted and bound to the row,
  the handoff id and the destination origin. Returns the handoff id for the hop-2 URL."""
  handoff_id = new_oauth_flow_id()
  ctx = lambda column: _handoff_context(flow.id, handoff_id, flow.user_id, flow.origin, column)  # noqa: E731
  try:
    row = (
      await session.execute(
        text("""
          UPDATE oauth_flows
             SET handoff_id = :h, handoff_code = :code, handoff_error = :error, handoff_expires_at = :expires
           WHERE id = :id AND handoff_id IS NULL AND used_at IS NOT NULL
          RETURNING id
        """),
        {
          "h": handoff_id,
          "code": None if provider_code is None else encrypt_oauth_flow_value(provider_code, ctx("handoff_code")),
          "error": None if provider_error is None else encrypt_oauth_flow_value(provider_error, ctx("handoff_error")),
          "expires": datetime.now(UTC) + timedelta(seconds=OAUTH_FLOW_HANDOFF_TTL_SECONDS),
          "id": flow.id,
        },
      )
    ).one_or_none()
  except Exception as e:
    raise RuntimeError(f"Failed to mint OAuth handoff: {e}") from e
  if row is None:
    raise RuntimeError("Failed to mint OAuth handoff: flow already handed off")
  return handoff_id


async def _keep_spent_oauth_flow(session: AsyncSession, row: dict) -> None:
  """Put back what is left of a flow once its handoff is claimed: who started it, where it finishes, and when it was
  started and used. No verifier, no connector state, no provider result. Consumed and without a handoff, so no consume
  can match it again; purged with the rest an hour after expiry. Best-effort: without it a second delivery of the same
  provider redirect is refused as unknown, which is what happened before it existed."""
  try:
    async with session.begin_nested():
      await session.execute(
        text("""
          INSERT INTO oauth_flows (id, kind, company_id, user_id, origin, redirect_uri, return_to, created_at, expires_at, used_at)
          VALUES (:id, :kind, :company_id, :user_id, :origin, :redirect_uri, :return_to, :created_at, :expires_at, :used_at)
        """),
        {k: row[k] for k in ("id", "kind", "company_id", "user_id", "origin", "redirect_uri", "return_to", "created_at", "expires_at", "used_at")},
      )
  except Exception as e:
    log.warning("spent oauth flow could not be kept", error=str(e))


async def consume_oauth_flow_handoff(session: AsyncSession, handoff_id: str, origin: str, kind: OAuthFlowKind) -> OAuthFlowHandoff | None:
  """Hop 2: claim the handoff once, only from the origin it was minted for. DELETE RETURNING, so the held provider
  code leaves the database the moment it is read; the row comes back as a spent row without it
  (_keep_spent_oauth_flow). None for every failure, including unreadable ciphertext."""
  try:
    row = (
      (
        await session.execute(
          text(f"""
            DELETE FROM oauth_flows
             WHERE handoff_id = :h AND origin = :origin AND kind = :kind AND handoff_expires_at > now()
            RETURNING {FLOW_COLUMNS}, created_at, expires_at, used_at, handoff_code, handoff_error
          """),
          {"h": handoff_id, "origin": origin, "kind": kind},
        )
      )
      .mappings()
      .one_or_none()
    )
  except Exception:
    return None
  if row is None:
    return None
  data = dict(row)
  await _keep_spent_oauth_flow(session, data)
  try:
    flow = _row_to_flow(data)
    user_id = str(data["user_id"])

    def opened(column: str) -> str | None:
      value = data[column]
      return None if value is None else decrypt_oauth_flow_value(value, _handoff_context(data["id"], handoff_id, user_id, data["origin"], column))

    return OAuthFlowHandoff(
      **{f: getattr(flow, f) for f in OAuthFlow.__dataclass_fields__},
      provider_code=opened("handoff_code"),
      provider_error=opened("handoff_error"),
    )
  except Exception:
    # The row is already gone. Tampered or unreadable credentials get the same answer as an unknown handoff.
    return None


async def purge_expired_oauth_flows(session: AsyncSession) -> None:
  """Drop rows nothing can consume any more: an hour past state expiry, and for handed-off rows an hour past handoff
  expiry too."""
  cutoff = datetime.now(UTC) - timedelta(hours=1)
  try:
    await session.execute(
      text("DELETE FROM oauth_flows WHERE expires_at < :cutoff AND (handoff_expires_at IS NULL OR handoff_expires_at < :cutoff)"),
      {"cutoff": cutoff},
    )
  except Exception as e:
    raise RuntimeError(f"Failed to purge OAuth flows: {e}") from e
