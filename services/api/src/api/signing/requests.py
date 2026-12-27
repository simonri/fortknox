"""Signing requests (src/lib/signing/requests.ts, corporate.api.07): the parts closing's board signing of an årsredovisning calls.
Stubs (PLAN 4.10), needed by closing.api.09."""

from collections.abc import Sequence
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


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
