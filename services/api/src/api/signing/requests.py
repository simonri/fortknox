"""Signing requests: create, read, cancel and remind (port of src/lib/signing/requests.ts). The one implementation behind the app's session
routes and the v1 and MCP doors; the signer's side (the BankID ceremony) is ceremony.py.

A signer may be locked to a person: a member with a BankID login is locked to that identity (never copied); a personnummer the sender typed
in the app is stored hashed and encrypted in signing_signer_private and sent to TIC so only that person can sign. The v1 and MCP doors never
carry a personnummer (their inputs are strict, and staging refuses personnummer keys).

A new request and a new link are committed before their mail goes out (keep_written), as Accounted's writes were autocommitted. `now` is
epoch milliseconds."""

import time
from collections import Counter
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal, NamedTuple, TypedDict
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.service import COMPANY_ADMIN_ROLES
from api.auth import bankid
from api.auth.bankid_signer import has_bankid_login, normalize_signer_personal_number
from api.auth.service import get_company_role
from api.billing import service as billing
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.journal_rpc import RpcError, as_rpc_error
from api.bookkeeping.rows import pg_error_message
from api.common.observability.redact import iso_string
from api.common.switches.signing_switch import arsredovisning_signing_enabled_for, signing_enabled_for
from api.common.zod import js_trim
from api.companies import capabilities
from api.companies.attribution import acting_byra_name
from api.companies.entitlement_keys import CAPABILITY
from api.events.bus import event_bus
from api.events.types import SigningCancelled, SigningRequested, event
from api.mailer import brand_sender, send_signing_request
from api.signing import bankid_provider, repository
from api.signing.document import SignableDocument, load_signable_document, pdf_page_count
from api.signing.tokens import generate_signing_token, signing_url
from api.signing.types import (
  SIGNING_DEFAULT_TTL_DAYS,
  SIGNING_MAX_ANNUAL_REPORT_SIGNERS,
  SIGNING_MAX_SIGNERS,
  SIGNING_MAX_TTL_DAYS,
  SIGNING_REMIND_INTERVAL_MS,
  SignerLockKind,
  request_state,
)
from api.transactions.payments.order_release import keep_written

# A BankID start in the last few minutes means the signer may be signing right now.
_SESSION_ACTIVE_MS: Final = 5 * 60 * 1000


class SignerInput(TypedDict):
  name: str
  email: str | None
  role_label: str | None
  # A member of the company; locked to their BankID login when they have one.
  user_id: str | None
  # Typed in the app's dialog only; locks the signer to this person.
  personal_number: str | None
  # The årsredovisning slot this signer fills (annual-report requests only).
  annual_report_signature_id: str | None


class CreateSigningRequestInput(TypedDict):
  document_id: str
  title: str
  message: str | None
  signers: list[SignerInput]
  expires_in_days: int | None
  # Mail each signer who has an email address (None: yes).
  send_email: bool | None
  created_via: Literal["app", "api", "mcp"]
  # The board's signatures on a locked årsredovisning version.
  annual_report_version_id: str | None


class SigningAvailability(TypedDict):
  # Signing is offered to this company: the rollout includes it and a BankID provider is wired.
  offered: bool
  # It may send a document for signing: offered, and its plan (or trial) holds the signing capability.
  available: bool
  # It may send a locked årsredovisning to its board: available, and the årsredovisning rollout includes it.
  arsredovisning: bool


async def signing_availability(session: AsyncSession, company_id: UUID) -> SigningAvailability:
  """Whether this company may start a signing, the one answer every door asks (the app, v1, MCP, the årsredovisning request): the
  SIGNING_ENABLED rollout, a wired BankID provider and the paid capability. Signing a request already sent and reading what was signed
  never ask it."""
  offered = signing_enabled_for(str(company_id)) and bankid_provider.resolve_bankid_signing() is not None
  available = offered and await capabilities.has_capability(session, company_id, CAPABILITY.signing)
  return {"offered": offered, "available": available, "arsredovisning": available and arsredovisning_signing_enabled_for(str(company_id))}


async def signing_start_refusal(
  session: AsyncSession, company_id: UUID, *, arsredovisning: bool = False
) -> Literal["SIGNING_UNAVAILABLE", "SIGNING_CAPABILITY_BLOCKED"] | None:
  """Why this company may not start a signing, or None when it may."""
  state = await signing_availability(session, company_id)
  if not state["offered"]:
    return "SIGNING_UNAVAILABLE"
  if not state["available"]:
    return "SIGNING_CAPABILITY_BLOCKED"
  if arsredovisning and not state["arsredovisning"]:
    return "SIGNING_UNAVAILABLE"
  return None


@dataclass(frozen=True, slots=True)
class CheckedSigner:
  position: int
  name: str
  email: str | None
  role_label: str | None
  user_id: str | None
  lock: SignerLockKind
  personal_number: str | None = field(repr=False)
  annual_report_signature_id: str | None


def _clean(value: str | None) -> str | None:
  return js_trim(value or "") or None


def _refused(code: str, details: Any = None) -> OperationOutcome:
  return OperationOutcome(ok=False, code=code, details=details)


def _invalid_signers(reason: str) -> OperationOutcome:
  return _refused("SIGNING_SIGNERS_INVALID", {"reason": reason})


async def check_signers(
  session: AsyncSession, company_id: UUID, signers: Sequence[SignerInput], *, same_person_may_sign_twice: bool = False
) -> OperationOutcome:
  """The signer rules create_signing_request applies (names, duplicates, membership, personnummer, the lock), without writing: data is a
  list of CheckedSigner.

  On an årsredovisning one person may hold two slots (styrelseledamot and VD): each slot is its own signature, so the same address, member
  or personnummer may appear twice there and nowhere else."""
  if not 1 <= len(signers) <= (SIGNING_MAX_ANNUAL_REPORT_SIGNERS if same_person_may_sign_twice else SIGNING_MAX_SIGNERS):
    return _invalid_signers("count")
  asked = [user_id for s in signers if (user_id := _clean(s["user_id"]))]
  members = await repository.member_ids(session, company_id, asked) if asked else set[str]()
  seen: Counter[tuple[str, str]] = Counter()

  def repeated(kind: str, value: str) -> bool:
    seen[kind, value] += 1
    return seen[kind, value] > 1 and not same_person_may_sign_twice

  checked: list[CheckedSigner] = []
  for position, signer in enumerate(signers, start=1):
    name = _clean(signer["name"])
    if not name:
      return _invalid_signers("name")
    email = (_clean(signer["email"]) or "").lower() or None
    if email and repeated("email", email):
      return _invalid_signers("duplicate_email")
    user_id = _clean(signer["user_id"])
    if user_id:
      if user_id not in members:
        return _invalid_signers("not_a_member")
      if repeated("member", user_id):
        return _invalid_signers("duplicate_member")
    personal_number = None
    if _clean(signer["personal_number"]):
      personal_number = normalize_signer_personal_number(signer["personal_number"])
      if personal_number is None:
        return _invalid_signers("personnummer")
      if repeated("personnummer", personal_number):
        return _invalid_signers("duplicate_personnummer")
    lock: SignerLockKind = "none"
    if personal_number:
      lock = "personnummer"
    elif user_id and await has_bankid_login(session, UUID(user_id)):
      lock = "member"
    slot = _clean(signer["annual_report_signature_id"])
    checked.append(CheckedSigner(position, name, email, _clean(signer["role_label"]), user_id, lock, personal_number, slot))
  return OperationOutcome(ok=True, data=checked)


@dataclass(frozen=True, slots=True)
class _Checked:
  """What was asked for, past every rule."""

  title: str
  message: str | None
  document: SignableDocument
  signers: list[CheckedSigner]
  valid_days: int
  send_email: bool


async def _check(ctx: OperationContext, input_: CreateSigningRequestInput, *, preview: bool) -> _Checked | OperationOutcome:
  """Every rule of a new signing request. A preview reads rows only: the file's bytes and what the month includes are checked when the
  request is made."""
  for_annual_report = bool(input_["annual_report_version_id"])
  refusal = await signing_start_refusal(ctx.session, ctx.company_id, arsredovisning=for_annual_report)
  if refusal:
    return _refused(refusal)
  title = _clean(input_["title"])
  if not title:
    return _refused("VALIDATION_ERROR", {"field": "title"})
  # A signed document past what the month includes waits for a subscription and an admin's acceptance; an annual report's signing is always
  # included.
  if not preview and not for_annual_report:
    usage = await billing.usage_gate_refusal(ctx.session, ctx.company_id, "signing")
    if usage is not None:
      return OperationOutcome(ok=False, code=usage["code"], details=usage.get("details"), message_sv=usage.get("messageSv"))
  document = await load_signable_document(ctx.session, str(ctx.company_id), input_["document_id"], check_bytes=not preview)
  if isinstance(document, str):
    return _refused(document)
  checked = await check_signers(ctx.session, ctx.company_id, input_["signers"], same_person_may_sign_twice=for_annual_report)
  if not checked.ok:
    return checked
  signers: list[CheckedSigner] = checked.data
  # An annual-report request has one slot per signer; any other request none.
  if any((s.annual_report_signature_id is not None) != for_annual_report for s in signers):
    return _invalid_signers("annual_report_slots")
  asked_days = input_["expires_in_days"]
  valid_days = min(max(int(SIGNING_DEFAULT_TTL_DAYS if asked_days is None else asked_days), 1), SIGNING_MAX_TTL_DAYS)
  return _Checked(title, _clean(input_["message"]), document, signers, valid_days, input_["send_email"] is not False)


class Requester(NamedTuple):
  company_name: str
  requester: str


async def describe_requester(session: AsyncSession, company_id: str, user_id: str) -> Requester:
  """Who asks, for the mail and the signer's page: the byrå's team name when the sender acts through the company's byrå
  team, else the sender's own name, else the company's."""
  company = await repository.company_name_and_team(session, company_id)
  company_name = js_trim((company and company["name"]) or "") or "Företaget"
  byra = await acting_byra_name(session, company["team_id"] if company else None, user_id)
  if byra:
    return Requester(company_name, byra)
  return Requester(company_name, js_trim(await repository.profile_name(session, user_id) or "") or company_name)


@as_rpc_error
async def _store(
  session: AsyncSession, ctx: OperationContext, input_: CreateSigningRequestInput, checked: _Checked, hashes: list[str], expires: datetime
) -> tuple[str, list[str]]:
  """The request with its signers, whole or not at all: its id and theirs, in their order."""
  version_id = input_["annual_report_version_id"]
  request_id = await repository.insert_request(
    session,
    {
      "company_id": ctx.company_id,
      "created_by": ctx.user_id,
      "created_via": input_["created_via"],
      "document_id": UUID(checked.document.id),
      "document_sha256": checked.document.sha256_hash,
      "title": checked.title,
      "message": checked.message,
      "annual_report_version_id": UUID(version_id) if version_id else None,
      "expires_at": expires,
    },
  )
  signer_ids: list[str] = []
  for signer, token_hash in zip(checked.signers, hashes, strict=True):
    slot = signer.annual_report_signature_id
    signer_id = await repository.insert_signer(
      session,
      {
        "company_id": ctx.company_id,
        "signing_request_id": UUID(request_id),
        "position": signer.position,
        "name": signer.name,
        "email": signer.email,
        "role_label": signer.role_label,
        "user_id": UUID(signer.user_id) if signer.user_id else None,
        "lock_kind": signer.lock,
        "annual_report_signature_id": UUID(slot) if slot else None,
        "token_hash": token_hash,
      },
    )
    signer_ids.append(signer_id)
    if number := signer.personal_number:
      await repository.insert_personnummer_lock(session, ctx.company_id, signer_id, bankid.hash_personal_number(number), bankid.encrypt_personal_number(number))
  return request_id, signer_ids


async def create_signing_request(ctx: OperationContext, input_: CreateSigningRequestInput, *, now: float | None = None) -> OperationOutcome:
  """Create a signing request over an archived PDF and mail the signers who have an address: data {signing_request_id, status, title,
  document_id, document_sha256, expires_at, signers}. A signer's url is answered only when no mail carried it: the URL is the credential."""
  checked = await _check(ctx, input_, preview=False)
  if isinstance(checked, OperationOutcome):
    return checked
  session, signers, document = ctx.session, checked.signers, checked.document
  at = _instant(_now(now))
  expires = at + timedelta(days=checked.valid_days)
  tokens = [generate_signing_token() for _ in signers]
  try:
    request_id, signer_ids = await _store(session, ctx, input_, checked, [token.hash for token in tokens], expires)
  except RpcError as e:
    # Without the driver's error, whose text quotes the rows.
    return OperationOutcome(ok=False, code="INTERNAL_ERROR", error=RpcError(e.message, e.code))
  await keep_written(session)

  base_url = await brand_sender.get_base_url_for_company(ctx.company_id)
  mailed = checked.send_email and any(s.email for s in signers)
  sender = await describe_requester(session, str(ctx.company_id), str(ctx.user_id)) if mailed else None
  # The bytes are in hand already: the mail's document card says how many pages.
  page_count = await pdf_page_count(document.bytes) if sender else None
  results: list[dict[str, Any]] = []
  for signer, signer_id, token in zip(signers, signer_ids, tokens, strict=True):
    url = signing_url(base_url, token.token)
    email_sent = False
    if sender and signer.email:
      email_sent = await send_signing_request.send_signing_request_mail(
        session=session,
        company_id=ctx.company_id,
        company_name=sender.company_name,
        requester=sender.requester,
        title=checked.title,
        email=signer.email,
        url=url,
        expires_at=iso_string(expires),
        message=checked.message,
        page_count=page_count,
        signer_count=len(signers),
        log=ctx.log,
      )
    if email_sent:
      try:
        async with session.begin_nested():
          await repository.mark_link_sent(session, signer_id, at)
      except DBAPIError as e:
        ctx.log.warning("signing link mail not logged on the signer", message=pg_error_message(e))
    results.append(
      {
        "signer_id": signer_id,
        "position": signer.position,
        "name": signer.name,
        "email": signer.email,
        # The årsredovisning slot this signer fills, on a request over a locked version.
        "annual_report_signature_id": signer.annual_report_signature_id,
        "lock": signer.lock,
        "email_sent": email_sent,
        "url": None if email_sent else url,
      }
    )

  requested = SigningRequested(
    signing_request_id=request_id,
    document_id=document.id,
    signer_count=len(signers),
    created_via=input_["created_via"],
    annual_report_version_id=input_["annual_report_version_id"],
    user_id=str(ctx.user_id),
    company_id=str(ctx.company_id),
  )
  await event_bus.emit(event(requested), session=session)
  return OperationOutcome(
    ok=True,
    created=True,
    data={
      "signing_request_id": request_id,
      "status": "open",
      "title": checked.title,
      "document_id": document.id,
      "document_sha256": document.sha256_hash,
      "expires_at": iso_string(expires),
      "signers": results,
    },
  )


async def preview_signing_request(ctx: OperationContext, input_: CreateSigningRequestInput) -> OperationOutcome:
  """What create_signing_request would do, with every rule it applies and nothing stored, minted or mailed: the staging preview an approver
  reads and the ?dry_run=true answer. The links are the credential, so they exist only after the real call. Deterministic for unchanged
  state (no expiry instant, the validity in days instead), so a pinned preview stays valid."""
  checked = await _check(ctx, input_, preview=True)
  if isinstance(checked, OperationOutcome):
    return checked
  return _preview(
    {
      "document_id": checked.document.id,
      "file_name": checked.document.file_name,
      "document_sha256": checked.document.sha256_hash,
      "title": checked.title,
      "message": checked.message,
      "valid_days": checked.valid_days,
      "signers": [
        {
          "position": s.position,
          "name": s.name,
          "email": s.email,
          "role_label": s.role_label,
          "lock": s.lock,
          "email_will_be_sent": checked.send_email and s.email is not None,
        }
        for s in checked.signers
      ],
      "urls": None,
    }
  )


def _preview(preview: dict[str, Any]) -> OperationOutcome:
  return OperationOutcome(ok=True, dry_run=True, preview=preview)


def _signer_view(row: dict[str, Any]) -> dict[str, Any]:
  return {
    "signer_id": row["id"],
    "position": row["position"],
    "name": row["name"],
    "email": row["email"],
    "annual_report_signature_id": row["annual_report_signature_id"],
    "role_label": row["role_label"],
    "user_id": row["user_id"],
    "lock": row["lock_kind"],
    "status": row["status"],
    "signed_at": row["signed_at"],
    # The name in the BankID the signer signed with.
    "bankid_name": js_trim(" ".join(part for part in (row["bankid_given_name"], row["bankid_surname"]) if part)) or None,
    "declined_at": row["declined_at"],
    "decline_reason": row["decline_reason"],
    "last_error_code": row["last_error_code"],
    "link_sent_at": row["link_sent_at"],
    "last_reminded_at": row["last_reminded_at"],
  }


async def _views(ctx: OperationContext, requests: list[dict[str, Any]], now: float | None) -> list[dict[str, Any]]:
  """Each request as the sender sees it (SigningRequestView), with its signers."""
  if not requests:
    return []
  at = _now(now)
  signers = await repository.request_signers(ctx.session, ctx.company_id, [r["id"] for r in requests])
  return [
    {
      "signing_request_id": row["id"],
      "title": row["title"],
      "message": row["message"],
      "state": request_state(row, at),
      "document_id": row["document_id"],
      "document_sha256": row["document_sha256"],
      "annual_report_version_id": row["annual_report_version_id"],
      "created_by": row["created_by"],
      "created_via": row["created_via"],
      "created_at": row["created_at"],
      "expires_at": row["expires_at"],
      "completed_at": row["completed_at"],
      "declined_at": row["declined_at"],
      "cancelled_at": row["cancelled_at"],
      "signed_document_id": row["signed_document_id"],
      "evidence_document_id": row["evidence_document_id"],
      "signers": [_signer_view(s) for s in signers if s["signing_request_id"] == row["id"]],
    }
    for row in requests
  ]


async def list_signing_requests(
  ctx: OperationContext,
  *,
  document_id: str | None = None,
  annual_report_version_id: str | None = None,
  status: Literal["open", "completed", "declined", "cancelled"] | None = None,
  limit: int = 50,
  now: float | None = None,
) -> list[dict[str, Any]]:
  """The company's requests (SigningRequestView), newest first, with their signers."""
  rows = await repository.company_requests(
    ctx.session,
    ctx.company_id,
    document_id=document_id,
    annual_report_version_id=annual_report_version_id,
    status=status,
    limit=min(max(limit, 1), 200),
  )
  return await _views(ctx, rows, now)


async def get_signing_request(ctx: OperationContext, signing_request_id: str, *, now: float | None = None) -> OperationOutcome:
  """Data is the SigningRequestView."""
  row = await repository.company_request(ctx.session, ctx.company_id, signing_request_id)
  if row is None:
    return _refused("SIGNING_REQUEST_NOT_FOUND")
  return OperationOutcome(ok=True, data=(await _views(ctx, [row], now))[0])


async def _request_to_manage(ctx: OperationContext, signing_request_id: str) -> dict[str, Any] | OperationOutcome:
  """The request, for its sender, an owner or an admin: they may cancel or chase it."""
  request = await repository.company_request(ctx.session, ctx.company_id, signing_request_id)
  if request is None:
    return _refused("SIGNING_REQUEST_NOT_FOUND")
  if request["created_by"] != str(ctx.user_id):
    role = await get_company_role(ctx.session, ctx.user_id, company_id=ctx.company_id)
    if not role.ok or role.role not in COMPANY_ADMIN_ROLES:
      message = "Bara den som skickade signeringen, företagets ägare eller en administratör kan ändra den."
      return OperationOutcome(ok=False, code="FORBIDDEN", message_sv=message)
  return request


async def cancel_signing_request(ctx: OperationContext, signing_request_id: str, *, now: float | None = None, dry_run: bool = False) -> OperationOutcome:
  """Cancel an open request: its links stop working and a BankID signing in progress is stopped at TIC. Cancelling twice answers the same; a
  request that completed or was declined cannot be cancelled. Signatures already made stay, as evidence. Data is {signing_request_id,
  cancelled: True}."""
  request = await _request_to_manage(ctx, signing_request_id)
  if isinstance(request, OperationOutcome):
    return request
  cancelled = OperationOutcome(ok=True, data={"signing_request_id": request["id"], "cancelled": True})
  if request["status"] == "cancelled":
    return cancelled
  if request["status"] != "open":
    return _refused("SIGNING_REQUEST_CLOSED")
  if dry_run:
    return _preview({"signing_request_id": request["id"], "title": request["title"], "will_cancel": True})
  session = ctx.session
  if not await repository.cancel_request(session, ctx.company_id, request["id"], _instant(_now(now))):
    return _refused("SIGNING_REQUEST_CLOSED")

  # Best effort: a session still open at TIC can no longer be recorded anyway, and one not cancelled expires on its own.
  provider = bankid_provider.resolve_bankid_signing()
  for signer in await repository.running_sessions(session, request["id"]):
    if provider is not None:
      with suppress(Exception):
        await provider.cancel(signer["bankid_session_id"])
    await repository.end_bankid_session(session, signer["id"], signer["bankid_session_id"], None)
  payload = SigningCancelled(signing_request_id=request["id"], user_id=request["created_by"], company_id=str(ctx.company_id))
  await event_bus.emit(event(payload), session=session)
  return cancelled


def _epoch_ms(iso: str | None) -> float:
  return datetime.fromisoformat(iso).timestamp() * 1000 if iso else 0


async def remind_signer(ctx: OperationContext, signing_request_id: str, signer_id: str, *, now: float | None = None, dry_run: bool = False) -> OperationOutcome:
  """Mail a pending signer again, at most once per SIGNING_REMIND_INTERVAL_MS: data {signing_request_id, signer_id, email_sent, url}. The
  reminder carries a new link and the old one stops working (only its hash is kept), so it is refused while the signer may be in a BankID
  signing right now. A signer without an address, or whose mail did not go out, gets the new link answered for the sender to hand over (the
  first one was shown only once)."""
  session, at = ctx.session, _now(now)
  request = await _request_to_manage(ctx, signing_request_id)
  if isinstance(request, OperationOutcome):
    return request
  if request_state(request, at) != "open":
    return _refused("SIGNING_REQUEST_CLOSED")
  signers = await repository.request_signers(session, ctx.company_id, [request["id"]])
  signer = next((s for s in signers if s["id"] == signer_id.lower()), None)
  if signer is None:
    return _refused("SIGNING_SIGNER_NOT_FOUND")
  if signer["status"] != "pending":
    return _refused("SIGNING_SIGNER_NOT_PENDING")
  last_mail = max(_epoch_ms(signer["link_sent_at"]), _epoch_ms(signer["last_reminded_at"]))
  if signer["email"] and last_mail > 0 and at - last_mail < SIGNING_REMIND_INTERVAL_MS:
    return _refused("SIGNING_REMIND_TOO_SOON")
  started = signer["bankid_session_started_at"]
  if signer["bankid_session_id"] and started and at - _epoch_ms(started) < _SESSION_ACTIVE_MS:
    return _refused("SIGNING_SESSION_ACTIVE")
  # The new link is the credential: it exists only after the real call.
  if dry_run:
    names = {"signer_id": signer["id"], "signer_name": signer["name"], "email": signer["email"]}
    return _preview({"signing_request_id": request["id"], **names, "url": None})

  token = generate_signing_token()
  if not await repository.rotate_link(session, signer["id"], token.hash, _instant(at)):
    return _refused("SIGNING_SIGNER_NOT_PENDING")
  await keep_written(session)

  url = signing_url(await brand_sender.get_base_url_for_company(ctx.company_id), token.token)
  email_sent = False
  if signer["email"]:
    sender = await describe_requester(session, str(ctx.company_id), request["created_by"])
    email_sent = await send_signing_request.send_signing_request_mail(
      session=session,
      company_id=ctx.company_id,
      company_name=sender.company_name,
      requester=sender.requester,
      title=request["title"],
      email=signer["email"],
      url=url,
      expires_at=request["expires_at"],
      message=request["message"],
      reminder=True,
      signer_count=len(signers),
      log=ctx.log,
    )
  data = {"signing_request_id": request["id"], "signer_id": signer["id"], "email_sent": email_sent, "url": None if email_sent else url}
  return OperationOutcome(ok=True, data=data)


def _now(now: float | None) -> float:
  return time.time() * 1000 if now is None else now


def _instant(ms: float) -> datetime:
  """`new Date(ms)`: whole milliseconds, the rest cut off."""
  return datetime.fromtimestamp(int(ms) / 1000, UTC)
