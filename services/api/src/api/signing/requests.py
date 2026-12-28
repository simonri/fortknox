"""Signing requests (src/lib/signing/requests.ts, corporate.api.07): the parts closing's board signing of an årsredovisning calls.
Stubs (PLAN 4.10), needed by closing.api.09, plus what the /signing-requests routes and the signer's page (corporate.api.01)
call; describe_requester is ported."""

from collections.abc import Sequence
from typing import Any, Literal, NamedTuple, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.common.zod import js_trim
from api.companies.attribution import acting_byra_name
from api.signing import repository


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


async def signing_start_refusal(
  session: AsyncSession, company_id: UUID, *, arsredovisning: bool = False
) -> Literal["SIGNING_UNAVAILABLE", "SIGNING_CAPABILITY_BLOCKED"] | None:
  """signingStartRefusal: why this company may not start a signing (the rollout, a wired BankID provider, the paid capability,
  and with `arsredovisning` that rollout too), None when it may."""
  raise PortStub("src/lib/signing/requests.ts:signingStartRefusal")


async def check_signers(session: AsyncSession, company_id: UUID, signers: Sequence[SignerInput], *, same_person_may_sign_twice: bool = False) -> Any:
  """checkSigners: the signer rules create_signing_request applies (names, duplicates, membership, personnummer, the lock),
  without writing. Answers an OperationOutcome whose data is the checked signers, or SIGNING_SIGNERS_INVALID."""
  raise PortStub("src/lib/signing/requests.ts:checkSigners")


async def create_signing_request(ctx: Any, input_: CreateSigningRequestInput) -> Any:
  """createSigningRequest (ctx = OperationContext): a signing request over an archived PDF, mailed to the signers who have an
  address. Answers an OperationOutcome of the CreatedSigningRequest, keyed as its JSON."""
  raise PortStub("src/lib/signing/requests.ts:createSigningRequest")


class SigningAvailability(TypedDict):
  # Signing is offered to this company: the rollout includes it and a BankID provider is wired.
  offered: bool
  # It may send a document for signing: offered, and its plan (or trial) holds the signing capability.
  available: bool
  # It may send a locked årsredovisning to its board: available, and the årsredovisning rollout includes it.
  arsredovisning: bool


async def signing_availability(session: AsyncSession, company_id: UUID) -> SigningAvailability:
  """signingAvailability: whether this company may start a signing, the one answer every door asks."""
  raise PortStub("src/lib/signing/requests.ts:signingAvailability")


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


async def list_signing_requests(
  ctx: Any,
  *,
  document_id: str | None = None,
  annual_report_version_id: str | None = None,
  status: Literal["open", "completed", "declined", "cancelled"] | None = None,
) -> list[dict[str, Any]]:
  """listSigningRequests: the company's requests (SigningRequestView), newest first, with their signers."""
  raise PortStub("src/lib/signing/requests.ts:listSigningRequests")


async def get_signing_request(ctx: Any, signing_request_id: str) -> Any:
  """getSigningRequest: an OperationOutcome whose data is the SigningRequestView."""
  raise PortStub("src/lib/signing/requests.ts:getSigningRequest")


async def cancel_signing_request(ctx: Any, signing_request_id: str) -> Any:
  """cancelSigningRequest: an OperationOutcome whose data is {signing_request_id, cancelled: True}."""
  raise PortStub("src/lib/signing/requests.ts:cancelSigningRequest")


async def remind_signer(ctx: Any, signing_request_id: str, signer_id: str) -> Any:
  """remindSigner: an OperationOutcome whose data is {signing_request_id, signer_id, email_sent, url}."""
  raise PortStub("src/lib/signing/requests.ts:remindSigner")
