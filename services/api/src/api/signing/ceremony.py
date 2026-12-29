"""The signer's side of a signing request (src/lib/signing/ceremony.ts): the page's description, the BankID start, the poll that
records the signature, a decline, and stopping a signing in progress. One implementation behind both doors: the public token
routes under /signera/{token} (anyone holding the link) and the member routes under /signing/me/{signer_id} (a logged-in
member who is the signer), so a member never needs the emailed link.

The rules:
  - The TIC session id lives on the signer row (never in the shared BankID flow cookie), so a login in progress in the same browser is
    untouched.
  - A short poll lease on the row: two concurrent polls never both ask TIC, which hands a completed result out at most twice.
  - The poll that sees the session complete checks that the signature binds this document (userNonVisibleData) and records it through
    record_signing_signature, which checks the lock, consumes the session and fills the årsredovisning slot in one transaction.
  - A personnummer is never logged and never answered; the collected signature only travels to signature_record.

A lease and a recorded signature are committed at once (keep_written), as Accounted's writes were autocommitted. `now` is epoch
milliseconds."""

import time
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.auth import bankid
from api.auth.bankid_signer import signer_personal_number_from_bankid_login
from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.bookkeeping.journal_rpc import RpcError
from api.common.js_error import js_slice
from api.common.zod import js_trim
from api.customers.personal_number_shape import mask_personnummer
from api.events.bus import event_bus
from api.events.types import SigningCompleted, SigningDeclined, SigningSignerSigned, event
from api.logging import Logger
from api.signing import repository, seal
from api.signing.bankid_provider import BankIdSigningFailure, BankIdSigningServices, BankIdSignStartInput, CollectedBankIdSignature, resolve_bankid_signing
from api.signing.brand import signing_sender_brand
from api.signing.requests import describe_requester
from api.signing.signature_record import RecordedSignature, SignatureEvidence, record_signing_signature
from api.signing.subjects import bankid_name_matches_slot, subject_for_signing, subject_statement
from api.signing.tokens import hash_signing_token, is_valid_signing_token_format
from api.signing.types import SIGNING_DECLINE_REASON_MAX, request_state
from api.signing.visible_data import SignedPayload, build_user_non_visible_data, build_user_visible_data, signature_binds_payload, signed_visible_text
from api.transactions.payments.order_release import keep_written

# How long one poll holds the row while it asks TIC.
_POLL_LEASE_MS: Final = 10_000
# Two starts this close are one click twice: the second is refused.
_START_COOLDOWN_MS: Final = 3_000

type SignerRefusal = Literal["invalid_format", "not_found", "not_signer"]


@dataclass(frozen=True, slots=True)
class SignerScope:
  """One signer of one request (a SigningRequestRow and a SigningSignerRow), for the request's own company."""

  session: AsyncSession
  request: dict[str, Any]
  signer: dict[str, Any]
  log: Logger


@dataclass(frozen=True, slots=True)
class ResolvedSigner:
  request: dict[str, Any]
  signer: dict[str, Any]


async def _load_scope(session: AsyncSession, signer: dict[str, Any] | None) -> ResolvedSigner | SignerRefusal:
  request = await repository.request_by_id(session, signer["signing_request_id"]) if signer else None
  # An archived company (also a migration reset's source) signs nothing more.
  if signer is None or request is None or not await repository.company_is_live(session, request["company_id"]):
    return "not_found"
  return ResolvedSigner(request, signer)


async def resolve_signer_by_token(session: AsyncSession, token: str) -> ResolvedSigner | SignerRefusal:
  """The signer of a clear link token (strict hash equality). Never log the token."""
  if not is_valid_signing_token_format(token):
    return "invalid_format"
  return await _load_scope(session, await repository.signer_by_token_hash(session, hash_signing_token(token)))


async def resolve_member_signer(session: AsyncSession, signer_id: str, user_id: str) -> ResolvedSigner | SignerRefusal:
  """The signer, for the logged-in member who is that signer."""
  signer = await repository.signer_by_id(session, signer_id)
  if signer and signer["user_id"] != user_id:
    return "not_signer"
  return await _load_scope(session, signer)


async def describe_for_signer(scope: SignerScope, now: float | None = None) -> dict[str, Any]:
  """The signer's page: the request, their own row and everyone asked to sign. No addresses, no personnummer."""
  request, signer = scope.request, scope.signer
  doc = await repository.document_file(scope.session, request["company_id"], request["document_id"])
  others = await repository.signers_as_shown(scope.session, request["id"])
  sender = await describe_requester(scope.session, request["company_id"], request["created_by"])
  brand = await signing_sender_brand(request["company_id"], session=scope.session)
  bankid_name = js_trim(" ".join(part for part in (signer["bankid_given_name"], signer["bankid_surname"]) if part))
  return {
    "request": {
      "title": request["title"],
      "message": request["message"],
      "company_name": sender.company_name,
      # The company's own logo, or None: the page draws its initials.
      "logo_url": brand.logo_url,
      "platform_name": brand.platform_name,
      "requester": sender.requester,
      "sent_at": request["created_at"],
      "file_name": doc["file_name"] if doc else "dokument.pdf",
      "sha256": request["document_sha256"],
      "state": request_state(request, now),
      "expires_at": request["expires_at"],
      # Everyone has signed and the signed copy is sealed: the page offers it for download.
      "signed_copy": request["status"] == "completed" and bool(request["signed_document_id"]),
    },
    "signer": {
      "position": signer["position"],
      "name": signer["name"],
      "role_label": signer["role_label"],
      "status": signer["status"],
      "signed_at": signer["signed_at"],
      "bankid_name": bankid_name or None,
      # Locked to one person's BankID (the page says so).
      "locked": signer["lock_kind"] != "none",
      "last_error_code": signer["last_error_code"],
    },
    "signers": others,
  }


def _provider_failure(failure: BankIdSigningFailure) -> OperationOutcome:
  if failure.code == "RATE_LIMITED":
    return _refused("SIGNING_RATE_LIMITED")
  if failure.code == "NOT_CONFIGURED":
    return _refused("SIGNING_UNAVAILABLE")
  return _refused("SIGNING_PROVIDER_ERROR", {"provider_code": failure.code})


def _refused(code: str, details: Any = None) -> OperationOutcome:
  return OperationOutcome(ok=False, code=code, details=details)


def _done(data: dict[str, Any]) -> OperationOutcome:
  return OperationOutcome(ok=True, data=data)


def _closed_for_signing(scope: SignerScope, now: float) -> OperationOutcome | None:
  if request_state(scope.request, now) != "open":
    return _refused("SIGNING_REQUEST_CLOSED")
  if scope.signer["status"] != "pending":
    return _refused("SIGNING_SIGNER_NOT_PENDING")
  return None


async def _locked_personal_number(scope: SignerScope) -> str | None:
  """The personnummer a locked signer signs with, or None when it is gone. Never logged."""
  signer = scope.signer
  if signer["lock_kind"] == "member":
    return await signer_personal_number_from_bankid_login(scope.session, UUID(signer["user_id"])) if signer["user_id"] else None
  stored = await repository.locked_personnummer(scope.session, signer["id"])
  return bankid.decrypt_stored_personal_number(stored) if stored else None


def _hidden_payload(scope: SignerScope, content_hash: str | None) -> str:
  payload: SignedPayload = {
    "v": 1,
    "kind": "accounted.signing",
    "request": scope.request["id"],
    "signer": scope.signer["id"],
    "sha256": scope.request["document_sha256"],
  }
  if content_hash:
    payload["content_hash"] = content_hash
  return build_user_non_visible_data(payload)


async def _cancel_at_bankid(provider: BankIdSigningServices, bankid_session_id: str) -> None:
  # Best effort: an order not cancelled expires on its own.
  with suppress(Exception):
    await provider.cancel(bankid_session_id)


async def start_signature(scope: SignerScope, *, end_user_ip: str, user_agent: str | None, now: float | None = None) -> OperationOutcome:
  """Start a BankID sign session for the signer: data {auto_start_token, qr_start_token, qr_start_secret, expires_at}. A session already
  running for them is cancelled at TIC first (a restart), so only the newest can be recorded (record_signing_signature checks the session
  id)."""
  at = _now(now)
  if closed := _closed_for_signing(scope, at):
    return closed
  session, request, signer = scope.session, scope.request, scope.signer
  started_at = signer["bankid_session_started_at"]
  if started_at and at - datetime.fromisoformat(started_at).timestamp() * 1000 < _START_COOLDOWN_MS:
    return _refused("SIGNING_RATE_LIMITED")
  provider = resolve_bankid_signing()
  if provider is None:
    return _refused("SIGNING_UNAVAILABLE")
  subject = await subject_for_signing(session, request)
  if isinstance(subject, str):
    return _refused(subject)
  personal_number = None
  if signer["lock_kind"] != "none":
    personal_number = await _locked_personal_number(scope)
    if personal_number is None:
      return _refused("SIGNING_SIGNER_MISMATCH")

  if signer["bankid_session_id"]:
    await _cancel_at_bankid(provider, signer["bankid_session_id"])

  doc = await repository.document_file(session, request["company_id"], request["document_id"])
  sender = await describe_requester(session, request["company_id"], request["created_by"])
  started = await provider.start(
    BankIdSignStartInput(
      end_user_ip=end_user_ip,
      user_agent=user_agent or None,
      user_visible_data=build_user_visible_data(
        title=request["title"],
        company_name=sender.company_name,
        file_name=doc["file_name"] if doc else "dokument.pdf",
        sha256=request["document_sha256"],
        signer_name=signer["name"],
        role_label=signer["role_label"],
        statement=subject_statement(subject, signer["role_label"], sender.company_name),
      ),
      user_non_visible_data=_hidden_payload(scope, subject.content_hash),
      personal_number=personal_number,
    )
  )
  if isinstance(started, BankIdSigningFailure):
    scope.log.warning("signing start refused by the provider", signerId=signer["id"], providerCode=started.code)
    return _provider_failure(started)

  if not await repository.store_bankid_session(session, signer["id"], started.session_id, _instant(at)):
    await _cancel_at_bankid(provider, started.session_id)
    return _refused("SIGNING_SIGNER_NOT_PENDING")
  return _done(
    {
      "auto_start_token": started.auto_start_token,
      "qr_start_token": started.qr_start_token,
      "qr_start_secret": started.qr_start_secret,
      "expires_at": started.expires_at,
    }
  )


async def poll_signature(scope: SignerScope, now: float | None = None) -> OperationOutcome:
  """Drive the signer's BankID session one step: data {state: idle | pending | failed | signed, ...}. The client calls it about once a
  second while the BankID app is open; the poll that sees the session complete records the signature, and when it was the last one seals the
  request (signed PDF and evidence package into the archive)."""
  session, request, signer = scope.session, scope.request, scope.signer
  if signer["status"] == "signed":
    return _done({"state": "signed", "signed_at": signer["signed_at"], "completed": request["status"] == "completed"})
  at = _now(now)
  if closed := _closed_for_signing(scope, at):
    return closed
  bankid_session_id = signer["bankid_session_id"]
  if not bankid_session_id:
    return _done({"state": "idle"})

  # Only one poll at a time asks TIC; the others answer pending and come back.
  if not await repository.take_poll_lease(session, signer["id"], bankid_session_id, now=_instant(at), until=_instant(at + _POLL_LEASE_MS)):
    return _done({"state": "pending", "hint_code": None, "qr_start_token": None, "qr_start_secret": None})
  # The other polls read the lease, and wait for no row lock while TIC answers.
  await keep_written(session)

  provider = resolve_bankid_signing()
  if provider is None:
    return _refused("SIGNING_UNAVAILABLE")
  poll = await provider.poll(bankid_session_id)
  if isinstance(poll, BankIdSigningFailure):
    await repository.release_poll_lease(session, signer["id"], bankid_session_id)
    return _provider_failure(poll)
  if poll.status == "pending":
    await repository.release_poll_lease(session, signer["id"], bankid_session_id)
    return _done({"state": "pending", "hint_code": poll.hint_code, "qr_start_token": poll.qr_start_token, "qr_start_secret": poll.qr_start_secret})
  if poll.status != "complete" or poll.signature is None:
    await repository.end_bankid_session(session, signer["id"], bankid_session_id, None)
    hint_code = poll.hint_code if poll.status == "failed" else None
    return _done({"state": "failed", "hint_code": hint_code, "code": "SIGNING_EVIDENCE_INCOMPLETE" if poll.status == "gone" else None})

  recorded = await _record(scope, bankid_session_id, poll.signature)
  if isinstance(recorded, OperationOutcome):
    await repository.end_bankid_session(session, signer["id"], bankid_session_id, recorded.code)
    return recorded

  completed = recorded["completed"]
  scope.log.info("signature recorded", signingRequestId=request["id"], signerId=signer["id"], completed=completed)
  signed = SigningSignerSigned(
    signing_request_id=request["id"], signer_id=signer["id"], position=signer["position"], signed_at=recorded["signed_at"], **_sender(request)
  )
  await event_bus.emit(event(signed), session=session)
  # TIC hands the signature out once: it is kept before anything else can fail.
  await keep_written(session)
  if completed:
    await _complete(scope)
  return _done({"state": "signed", "signed_at": recorded["signed_at"], "completed": completed})


async def _record(scope: SignerScope, bankid_session_id: str, signature: CollectedBankIdSignature) -> RecordedSignature | OperationOutcome:
  """Check that the signature binds this document and signer, and record it."""
  session, request, signer, log = scope.session, scope.request, scope.signer, scope.log
  subject = await subject_for_signing(session, request)
  if isinstance(subject, str):
    return _refused(subject)
  if not signature_binds_payload(signature.signature_xml, _hidden_payload(scope, subject.content_hash)):
    log.error("BankID signature does not bind the signing payload", signerId=signer["id"])
    return _refused("SIGNING_SIGNATURE_UNBOUND")
  # The board's årsredovisning: the signer's BankID name must be the slot's, or filing would fail at Bolagsverket's name check
  # (kontrollkod 1171).
  if request["annual_report_version_id"] and not bankid_name_matches_slot(signer["name"], signature.given_name, signature.surname):
    log.warning("BankID name does not match the årsredovisning slot", signerId=signer["id"])
    bankid_name = js_trim(f"{signature.given_name} {signature.surname}")
    return _refused("SIGNING_NAME_MISMATCH", {"bankid_name": bankid_name, "slot_name": signer["name"]})
  visible_text = signed_visible_text(signature.signature_xml)
  if not visible_text:
    return _refused("SIGNING_EVIDENCE_INCOMPLETE")

  evidence: SignatureEvidence = {
    "given_name": signature.given_name,
    "surname": signature.surname,
    "personnummer_hash": bankid.hash_personal_number(signature.personal_number),
    # What the Signeringsbevis prints: the app's one display form, the birth date visible and the last four digits hidden. Stored with the
    # signature and frozen with it, so a signature recorded before keeps the mask it was recorded with.
    "personnummer_masked": mask_personnummer(signature.personal_number),
    "completed_at": signature.completed_at,
    "user_visible_data": visible_text,
    "signature_xml": signature.signature_xml,
    "ocsp_response": signature.ocsp_response,
  }
  signer_id = UUID(signer["id"])
  try:
    try:
      result = await record_signing_signature(session, signer_id, bankid_session_id, evidence)
    except RpcError as e:
      # A signature is never lost to how its personnummer is masked: a database whose check refuses the display form gets the form it
      # accepts. The refused attempt rolled back whole.
      if e.code != "23514" or "personnummer_masked" not in e.message:
        raise
      log.warning("signing mask refused by the database: recorded with the earlier form", signerId=signer["id"])
      earlier: SignatureEvidence = {**evidence, "personnummer_masked": bankid.mask_personal_number(signature.personal_number)}
      result = await record_signing_signature(session, signer_id, bankid_session_id, earlier)
    return _refused(result) if isinstance(result, str) else result
  except RpcError as e:
    # Without the driver's error, whose text quotes the row: the evidence carries a personnummer.
    failure = RpcError(e.message, e.code)
  log.error("record_signing_signature failed", signerId=signer["id"], code=failure.code, error=failure.message)
  await repository.end_bankid_session(session, signer["id"], bankid_session_id, "SIGNING_RECORD_FAILED")
  raise failure


async def _complete(scope: SignerScope) -> None:
  """Seal the request everyone has signed, and say so. A seal that fails is retried on the next read."""
  session, request = scope.session, scope.request
  sealed: seal.SealedCopies | None = None
  try:
    async with session.begin_nested():
      sealed = await seal.seal_signing_request(session, request["id"], scope.log)
  except Exception:
    scope.log.exception("signing request seal failed; retried on the next read", signingRequestId=request["id"])
  completed = SigningCompleted(
    signing_request_id=request["id"],
    document_id=request["document_id"],
    signed_document_id=sealed.signed_document_id if sealed else None,
    evidence_document_id=sealed.evidence_document_id if sealed else None,
    annual_report_version_id=request["annual_report_version_id"],
    **_sender(request),
  )
  await event_bus.emit(event(completed), session=session)


async def cancel_signature_session(scope: SignerScope) -> OperationOutcome:
  """Stop the signer's BankID signing in progress: data {cancelled: True}; the page can start a new one."""
  signer = scope.signer
  if signer["bankid_session_id"] and signer["status"] == "pending":
    provider = resolve_bankid_signing()
    if provider is not None:
      await _cancel_at_bankid(provider, signer["bankid_session_id"])
    await repository.end_bankid_session(scope.session, signer["id"], signer["bankid_session_id"], None)
  return _done({"cancelled": True})


async def decline_signature(scope: SignerScope, *, reason: str | None, now: float | None = None) -> OperationOutcome:
  """The signer declines: data {declined: True}. Their row and the request close, the sender sees the reason. Signatures others already
  made stay, as evidence."""
  now_ms = _now(now)
  if closed := _closed_for_signing(scope, now_ms):
    return closed
  session, request, signer = scope.session, scope.request, scope.signer
  if signer["bankid_session_id"]:
    await cancel_signature_session(scope)
  at = _instant(now_ms)
  # The request first, in record_signing_signature's lock order (request, then signer): a signature racing the decline then sees a closed
  # request.
  if not await repository.decline_request(session, request["id"], at):
    return _refused("SIGNING_REQUEST_CLOSED")
  await repository.decline_signer(session, signer["id"], at, js_slice(js_trim(reason or ""), 0, SIGNING_DECLINE_REASON_MAX) or None)
  declined = SigningDeclined(signing_request_id=request["id"], signer_id=signer["id"], position=signer["position"], **_sender(request))
  await event_bus.emit(event(declined), session=session)
  return _done({"declined": True})


def _sender(request: dict[str, Any]) -> dict[str, Any]:
  return {"user_id": request["created_by"], "company_id": request["company_id"]}


def _now(now: float | None) -> float:
  return time.time() * 1000 if now is None else now


def _instant(ms: float) -> datetime:
  return datetime.fromtimestamp(ms / 1000, UTC)
