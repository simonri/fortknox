"""Enable Banking proxy for self-hosted instances (port of src/app/api/connect/bank/[...path]/route.ts, banking.api.01).

  GET    /connect/bank/aspsps                           bank list (rate-budgeted, no ownership)
  GET    /connect/bank/sessions/{id}                    must own the session
  GET    /connect/bank/accounts/{uid}/balances|transactions  must own the account
  POST   /connect/bank/auth                             start a bank authorization for one company (quota-checked)
  POST   /connect/bank/sessions                         finalize after consent, record the session in the ledger
  DELETE /connect/bank/sessions/{id}                    close an owned session

The instance calls this with its connector key; the proxy adds the app's Enable Banking JWT and forwards. The
instance never holds the EB credential. A strict path allowlist (never an open passthrough), a per-key and global
rate budget on every upstream call, a per-company connection quota at authorize time, and an ownership ledger so an
instance can only use sessions and accounts it obtained through its own key.

Consent handoff: POST /auth's redirect_url is rewritten to the hosted Enable Banking callback (already registered
with Enable Banking), and the upstream `state` is replaced by a signed connector state carrying the instance's own
return URL. The hosted callback (open_banking.callback) detects that state and redirects the browser back to the
instance with the code.

The connector auth wrapper, the upstream budget, the ledger and the state signer are mcp's (src/lib/connect/hosted/*):
stubs in api.mcp.service until mcp lands.
"""

import asyncio
import json
import re
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.common import fetch as fetch_module
from api.common.whatwg_url import url_origin
from api.mcp import service as connect
from api.open_banking.endpoints import router
from api.settings import settings

COMPANY_HEADER = "x-connector-company"
FETCH_TIMEOUT_S = 30
_PREFIX = "/connect/bank"

# Statuses that must carry no body (RFC 9110).
NULL_BODY_STATUS = frozenset({204, 205, 304})


def eb_base_url() -> str:
  """The Enable Banking base URL, https only (http only for loopback dev): forward_to_eb sends the EB JWT in
  Authorization, so a plaintext override would ship the credential unencrypted. Resolved per request so a bad
  setting fails the request (500 via the wrapper), never the import."""
  raw = re.sub(r"/+$", "", settings.ENABLE_BANKING_API_URL_PRODUCTION or settings.ENABLE_BANKING_API_URL or "https://api.enablebanking.com")
  url = urlsplit(raw)
  loopback = url.hostname in ("localhost", "127.0.0.1")
  if url.scheme != "https" and not (url.scheme == "http" and loopback):
    raise RuntimeError("ENABLE_BANKING_API_URL must be https: the EB JWT is sent in Authorization")
  return raw


def hosted_eb_callback() -> str:
  """The hosted Enable Banking callback: the web app's /extensions/enable-banking/callback on FRONTEND_BASE_URL
  (Accounted's `${NEXT_PUBLIC_APP_URL}/api/extensions/enable-banking/callback`; PLAN 1 decision 4 drops /api). The
  bank's redirect carries no bearer, so the web page is the hop that calls the API route with one (DECISIONS banking
  gate)."""
  return f"{re.sub(r'/+$', '', settings.FRONTEND_BASE_URL)}/extensions/enable-banking/callback"


def _json(body: dict[str, Any], status_code: int, headers: dict[str, str] | None = None) -> JSONResponse:
  return JSONResponse(body, status_code=status_code, headers=headers)


def _require_scope(ctx: connect.ConnectorContext) -> Response | None:
  if "bank_sync" in ctx.key.scopes:
    return None
  return _json({"error": "This connector key does not include bank sync", "code": "CONNECTOR_SCOPE_MISSING"}, 403)


def _company_ref(request: Request) -> str | None:
  return (request.headers.get(COMPANY_HEADER) or "").strip() or None


async def _budget_or_429(ctx: connect.ConnectorContext) -> Response | None:
  budget = await connect.reserve_upstream(ctx.session, "bank")
  if budget.get("ok"):
    return None
  ctx.log.warning("bank connector budget exhausted", scope=budget.get("scope"))
  return _json(
    {"error": "Bank connector is busy, try again shortly", "code": "CONNECTOR_RATE_LIMITED", "scope": budget.get("scope")},
    429,
    {"Retry-After": str(budget.get("retryAfterSec"))},
  )


class EbResult:
  def __init__(self, status: int, text: str | None, content_type: str | None, retry_after: str | None) -> None:
    self.status = status
    self.ok = 200 <= status <= 299
    self.text = text  # None for the RFC 9110 bodyless statuses
    self.content_type = content_type
    self.retry_after = retry_after  # the bank's Retry-After, so an installation can honour a 429's timing


async def forward_to_eb(method: str, path: str, body: Any = None, *, has_body: bool = False) -> EbResult:
  """Forward a request to Enable Banking with the app's JWT and read the body INSIDE the timeout window (an upstream
  that stalls mid-body must not hold the request open). A redirect is refused: following it would resend the JWT."""
  url = f"{eb_base_url()}{path}"
  init: fetch_module.FetchInit = {
    "method": method,
    "redirect": "error",
    "headers": {"Authorization": connect.get_authorization_header(), "Content-Type": "application/json", "Accept": "application/json"},
  }
  if has_body:
    init["body"] = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
  async with asyncio.timeout(FETCH_TIMEOUT_S):
    res = await fetch_module.fetch(url, init)
    text = None if res.status_code in NULL_BODY_STATUS else (await res.aread()).decode("utf-8", errors="replace")
  return EbResult(res.status_code, text, res.headers.get("content-type"), res.headers.get("retry-after"))


def passthrough(res: EbResult) -> Response:
  if res.text is None:
    return Response(None, status_code=res.status)
  headers = {"Content-Type": res.content_type or "application/json"}
  if res.retry_after:
    headers["Retry-After"] = res.retry_after
  return Response(res.text, status_code=res.status, headers=headers)


def _raw_url(request: Request) -> tuple[str, str]:
  """The undecoded path and the raw query of the request (the TS read request.url, which keeps percent-escapes)."""
  raw_path = request.scope.get("raw_path")
  path = raw_path.decode("latin-1") if isinstance(raw_path, bytes) else quote(request.url.path, safe="/%:@!$&'()*+,;=-._~")
  return path.split("?")[0], request.scope.get("query_string", b"").decode("latin-1")


def path_of(request: Request) -> str:
  path, _ = _raw_url(request)
  idx = path.find(_PREFIX)
  rest = "" if idx == -1 else path[idx + len(_PREFIX) :]
  return re.sub(r"/+$", "", rest.split("?")[0]) or "/"


def query_of(request: Request) -> str:
  _, query = _raw_url(request)
  return f"?{query}" if query else ""


def _decode_component(segment: str) -> str:
  """decodeURIComponent: a malformed escape throws (URIError), a 500 through the wrapper."""
  if re.search(r"%(?![0-9A-Fa-f]{2})", segment):
    raise ValueError("URI malformed")
  return unquote(segment, errors="strict")


def _encode_component(value: str) -> str:
  """encodeURIComponent."""
  return quote(value, safe="-_.!~*'()")


def _is_on_instance(url: str, instance_url: str | None) -> bool:
  if not instance_url:
    return False
  # new URL(...).origin on both sides; a URL that does not parse is not on the instance.
  a, b = url_origin(url), url_origin(instance_url)
  return a is not None and b is not None and a == b


def _not_allowed() -> Response:
  return _json({"error": "Not allowed", "code": "CONNECTOR_PATH_NOT_ALLOWED"}, 403)


def _not_owned() -> Response:
  return _json({"error": "Unknown connection for this key", "code": "CONNECTOR_NOT_OWNED"}, 404)


def _missing_company() -> Response:
  return _json({"error": "Missing X-Connector-Company header", "code": "CONNECTOR_COMPANY_MISSING"}, 400)


async def _json_body(request: Request) -> Any:
  return json.loads(await request.body())


_SESSION = re.compile(r"^/sessions/([^/]+)$")
_ACCOUNT = re.compile(r"^/accounts/([^/]+)/(balances|transactions)$")


async def handle_get(request: Request, ctx: connect.ConnectorContext) -> Response:
  scope_error = _require_scope(ctx)
  if scope_error:
    return scope_error
  path = path_of(request)

  # GET /aspsps: bank list. Rate-budgeted, no ownership.
  if path == "/aspsps":
    blocked = await _budget_or_429(ctx)
    if blocked:
      return blocked
    return passthrough(await forward_to_eb("GET", f"/aspsps{query_of(request)}"))

  # GET /sessions/{id}: must own the session.
  session_match = _SESSION.match(path)
  if session_match:
    session_id = _decode_component(session_match.group(1))
    owned = await connect.find_by_handle(ctx.session, {"keyId": ctx.key.id, "service": "bank", "handle": session_id})
    if not owned:
      return _not_owned()
    blocked = await _budget_or_429(ctx)
    if blocked:
      return blocked
    await connect.touch_connection(ctx.session, owned["id"])
    return passthrough(await forward_to_eb("GET", f"/sessions/{_encode_component(session_id)}"))

  # GET /accounts/{uid}/balances|transactions: must own the account.
  account_match = _ACCOUNT.match(path)
  if account_match:
    uid = _decode_component(account_match.group(1))
    owned = await connect.find_by_account_uid(ctx.session, {"keyId": ctx.key.id, "accountUid": uid})
    if not owned:
      return _not_owned()
    blocked = await _budget_or_429(ctx)
    if blocked:
      return blocked
    await connect.touch_connection(ctx.session, owned["id"])
    return passthrough(await forward_to_eb("GET", f"/accounts/{_encode_component(uid)}/{account_match.group(2)}{query_of(request)}"))

  return _not_allowed()


async def handle_post(request: Request, ctx: connect.ConnectorContext) -> Response:
  scope_error = _require_scope(ctx)
  if scope_error:
    return scope_error
  path = path_of(request)
  cref = _company_ref(request)

  # POST /auth: start a bank authorization for one company.
  if path == "/auth":
    if not cref:
      return _missing_company()
    try:
      payload = await _json_body(request)
    except ValueError:
      return _json({"error": "Invalid JSON", "code": "BAD_REQUEST"}, 400)
    payload = payload if isinstance(payload, dict) else {}
    instance_return = payload.get("redirect_url") if isinstance(payload.get("redirect_url"), str) else None
    if not instance_return or not _is_on_instance(instance_return, ctx.key.instance_url):
      return _json({"error": "redirect_url must be on the connector key's instance", "code": "CONNECTOR_REDIRECT_INVALID"}, 400)
    limit = ctx.key.limits.get("bank_connections_per_company")

    # Per-company connection quota (the sold package). Counting alone is a TOCTOU race under concurrent /auth calls,
    # so the pending row doubles as a reservation: fast-reject on the pre-count, insert, then RE-count and roll the
    # own row back when over the limit.
    def quota_exceeded() -> Response:
      return _json({"error": "Bank connection quota reached for this company", "code": "CONNECTOR_QUOTA_EXCEEDED", "limit": limit}, 403)

    held = await connect.count_held_connections(ctx.session, ctx.key.id, "bank", cref)
    if held >= (limit or 0):
      return quota_exceeded()
    blocked = await _budget_or_429(ctx)
    if blocked:
      return blocked

    instance_state = payload.get("state") if isinstance(payload.get("state"), str) else ""
    signed_state = connect.sign_connector_state({"kid": ctx.key.id, "svc": "bank", "ret": instance_return, "st": instance_state, "cref": cref})
    aspsp = payload.get("aspsp")
    provider = str(aspsp["name"]) if isinstance(aspsp, dict) and isinstance(aspsp.get("name"), str) else None
    pending_id = await connect.create_pending_connection(
      ctx.session, {"keyId": ctx.key.id, "service": "bank", "companyRef": cref, "provider": provider, "pendingState": signed_state}
    )
    held_after = await connect.count_held_connections(ctx.session, ctx.key.id, "bank", cref)
    if held_after > (limit or 0):
      await connect.delete_pending_connection_by_id(ctx.session, pending_id)
      return quota_exceeded()
    # Rewrite the redirect to the registered callback and swap in the signed state.
    eb_body = {**payload, "redirect_url": hosted_eb_callback(), "state": signed_state}
    return passthrough(await forward_to_eb("POST", "/auth", eb_body, has_body=True))

  # POST /sessions: finalize after consent, record the session in the ledger.
  if path == "/sessions":
    try:
      payload = await _json_body(request)
    except ValueError:
      return _json({"error": "Invalid JSON", "code": "BAD_REQUEST"}, 400)
    payload = payload if isinstance(payload, dict) else {}
    # The code is only exchanged AGAINST the state's own pending row: verified signature, this key, bank service,
    # and the row still pending.
    pending_state = payload.get("connector_state") if isinstance(payload.get("connector_state"), str) else None
    if not pending_state:
      return _json({"error": "Missing connector_state", "code": "BAD_REQUEST"}, 400)
    verified = connect.verify_connector_state(pending_state)
    if not verified.get("ok"):
      return _json({"error": "Invalid connector state", "code": "CONNECTOR_STATE_INVALID"}, 400)
    if verified["payload"].get("kid") != ctx.key.id or verified["payload"].get("svc") != "bank":
      return _json({"error": "State does not belong to this key", "code": "CONNECTOR_STATE_INVALID"}, 403)
    pending_row = await connect.find_pending_by_state(ctx.session, {"keyId": ctx.key.id, "pendingState": pending_state})
    if not pending_row:
      return _not_owned()
    blocked = await _budget_or_429(ctx)
    if blocked:
      return blocked
    # JSON.stringify drops an undefined code.
    eb_res = await forward_to_eb("POST", "/sessions", {"code": payload["code"]} if "code" in payload else {}, has_body=True)
    if eb_res.ok and eb_res.text is not None:
      try:
        session = json.loads(eb_res.text)
        if isinstance(session, dict) and session.get("session_id"):
          account_uids = [a.get("uid") for a in (session.get("accounts") or []) if isinstance(a, dict) and isinstance(a.get("uid"), str)]
          activated = await connect.activate_by_pending_state(
            ctx.session, {"keyId": ctx.key.id, "pendingState": pending_state, "handle": session["session_id"], "accountUids": account_uids}
          )
          if not activated:
            # The pending row was consumed between the precheck and now (a concurrent replay of the same state). An
            # unrecorded upstream session must not be handed out: close it and refuse.
            await forward_to_eb("DELETE", f"/sessions/{_encode_component(str(session['session_id']))}")
            return _json({"error": "Connector state already consumed", "code": "CONNECTOR_STATE_CONSUMED"}, 409)
      except Exception as err:
        ctx.log.warning("could not record session in ledger", err=str(err))
    return passthrough(eb_res)

  return _not_allowed()


async def handle_delete(request: Request, ctx: connect.ConnectorContext) -> Response:
  scope_error = _require_scope(ctx)
  if scope_error:
    return scope_error
  session_match = _SESSION.match(path_of(request))
  if not session_match:
    return _not_allowed()
  session_id = _decode_component(session_match.group(1))
  owned = await connect.find_by_handle(ctx.session, {"keyId": ctx.key.id, "service": "bank", "handle": session_id})
  if not owned:
    return _not_owned()
  blocked = await _budget_or_429(ctx)
  if blocked:
    return blocked
  res = await forward_to_eb("DELETE", f"/sessions/{_encode_component(session_id)}")
  # Revoke the ledger row only when the upstream delete took (or the session is already gone upstream): revoking on
  # a transient EB error would leave the remote session alive but unreachable via the proxy.
  if res.ok or res.status == 404:
    await connect.revoke_by_handle(ctx.session, {"keyId": ctx.key.id, "service": "bank", "handle": session_id})
  return passthrough(res)


@router.get("/connect/bank/{path:path}", summary="Enable Banking proxy (GET) for self-hosted instances", response_model=None, include_in_schema=False)
async def connect_bank_get(request: Request, path: str) -> Response:
  return await connect.with_connector_auth("connect.bank", handle_get)(request)


@router.post("/connect/bank/{path:path}", summary="Enable Banking proxy (POST) for self-hosted instances", response_model=None, include_in_schema=False)
async def connect_bank_post(request: Request, path: str) -> Response:
  return await connect.with_connector_auth("connect.bank", handle_post)(request)


@router.delete("/connect/bank/{path:path}", summary="Enable Banking proxy (DELETE) for self-hosted instances", response_model=None, include_in_schema=False)
async def connect_bank_delete(request: Request, path: str) -> Response:
  return await connect.with_connector_auth("connect.bank", handle_delete)(request)
