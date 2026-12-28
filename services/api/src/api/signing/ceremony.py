"""The signer's side of a signing request (src/lib/signing/ceremony.ts): the page's description, the BankID start, the poll that
records the signature, a decline, and stopping a signing in progress. One implementation behind both doors: the public token
routes under /signera/{token} (anyone holding the link) and the member routes under /signing/me/{signer_id} (a logged-in
member who is the signer).

Ported early by corporate.api.01: finding the signer and describing the request. The BankID half is stubs until
corporate.api.07 ports it."""

from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.common.port_stub import PortStub
from api.common.zod import js_trim
from api.logging import Logger
from api.signing import repository
from api.signing.brand import signing_sender_brand
from api.signing.requests import describe_requester
from api.signing.tokens import hash_signing_token, is_valid_signing_token_format
from api.signing.types import request_state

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


async def start_signature(scope: SignerScope, *, end_user_ip: str, user_agent: str | None) -> OperationOutcome:
  """startSignature: data {auto_start_token, qr_start_token, qr_start_secret, expires_at}. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/signing/ceremony.ts:startSignature")


async def poll_signature(scope: SignerScope) -> OperationOutcome:
  """pollSignature: where BankID stands; the poll that sees it complete records the signature. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/signing/ceremony.ts:pollSignature")


async def cancel_signature_session(scope: SignerScope) -> OperationOutcome:
  """cancelSignatureSession: data {cancelled: True}. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/signing/ceremony.ts:cancelSignatureSession")


async def decline_signature(scope: SignerScope, *, reason: str | None) -> OperationOutcome:
  """declineSignature: data {declined: True}; the request closes. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/signing/ceremony.ts:declineSignature")
