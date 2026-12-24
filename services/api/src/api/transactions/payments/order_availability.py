"""Whether a company can pay through the bank right now, from which of its accounts, and whether the provider has verified the company
(know your customer): what the payment dialog needs before it offers anything (port of src/lib/payments/orders/availability.ts).

Accounted kept the verification record with the service client; Fortknox has one session, and each read or write of the record is a
savepoint, so a record that fails never costs the caller the provider's answer.
"""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.bankid_signer import has_signer_on_file
from api.bookkeeping.rows import pg_error_message
from api.common.js_error import error_message
from api.common.port_stub import PortStub
from api.companies.org_number import company_org_number
from api.invoices.service import OperationOutcome
from api.onboarding import service as onboarding_service
from api.transactions.bank_feed_invites import iso_ms
from api.transactions.operation_context import OperationContext
from api.transactions.payments import initiation_provider, order_switched_on
from api.transactions.payments.initiation_provider import PaymentInitiationProvider, PaymentPartyContext, PaymentProviderError
from api.transactions.payments.order_payment_accounts import read_payment_accounts
from api.transactions.payments.order_readiness import payments_readiness
from api.transactions.payments.order_verification_record import (
  read_verification_record,
  record_verification_check,
  record_verification_link,
  verification_needs_refresh,
)
from api.transactions.payments.order_verification_state import derive_verification_state, verification_link_expires_at


def _logged(error: Exception) -> str:
  """The database's own message: SQLAlchemy's carries the statement's parameters, among them the form URL no log may hold."""
  return pg_error_message(error) if isinstance(error, DBAPIError) else error_message(error)


async def _open_availability(ctx: OperationContext) -> tuple[dict[str, Any], PaymentInitiationProvider | None]:
  """The availability and the provider behind it, for the readers that go on to the verification."""

  def unavailable(reason: str) -> tuple[dict[str, Any], None]:
    return {"available": False, "reason": reason, "provider": None, "accounts": [], "signer_known": False}, None

  if await initiation_provider.get_payment_initiation_provider(ctx.company_id) is None:
    return unavailable("no_provider")
  # Sandbox before the plan: a demo visitor is refused, never upsold.
  if await onboarding_service.is_sandbox_company(ctx.session, ctx.company_id):
    return unavailable("sandbox")
  door = await order_switched_on.open_payments_door(ctx)
  if not door["ok"]:
    return unavailable(door["reason"])
  provider = door["provider"]
  accounts = await read_payment_accounts(ctx.session, ctx.company_id)
  signer_known = await has_signer_on_file(ctx.session, ctx.user_id)
  return {"available": True, "reason": None, "provider": provider.id, "accounts": accounts, "signer_known": signer_known}, provider


async def get_payments_availability(ctx: OperationContext) -> dict[str, Any]:
  """getPaymentsAvailability: `{available, reason, provider, accounts, signer_known}`. reason says why not when available is False (no
  provider on this installation, a sandbox company, outside the pilot, or no paid plan); signer_known: the person has a BankID login on
  file, so signing needs no typed personnummer, never the number itself."""
  return (await _open_availability(ctx))[0]


async def get_payments_readiness(ctx: OperationContext) -> dict[str, Any]:
  """getPaymentsReadiness: the availability with `verification` (None when payments are not open to the company or it could not be read)
  and the `readiness` derived from both: what every payment surface in the browser asks first. The verification is read like GET
  /payments/verification (the stored answer while fresh, else the provider) and never fails the read: without it the readiness is
  verification_unknown and the payment's own refusal speaks."""
  availability, provider = await _open_availability(ctx)
  verification: dict[str, Any] | None = None
  if provider is not None:
    try:
      outcome = await _read_company_verification(ctx, provider)
      if outcome.ok:
        verification = outcome.data
    except PortStub:
      raise
    except Exception as error:
      ctx.log.warning("payments verification not read with availability", error=_logged(error))
  readiness = payments_readiness(available=availability["available"], accounts=availability["accounts"], verification=verification)
  return {**availability, "verification": verification, "readiness": readiness}


async def company_party(session: AsyncSession, company_id: UUID | str) -> PaymentPartyContext | None:
  """The company as the provider's KYC endpoints address it: by its organisationsnummer, in the corporate context."""
  org_number = await company_org_number(session, company_id)
  if not org_number:
    return None
  return {
    "companyId": company_id,
    "companyOrgNumber": org_number,
    "accountContext": "corporate",
    "debtorBic": "",
    "affiliatedAspspId": None,
    "signerPersonalNumber": None,
    "psuIpAddress": None,
    "psuUserAgent": None,
  }


def _view(record: Mapping[str, Any] | None, now: datetime) -> dict[str, Any]:
  """CompanyVerificationView, the company's verification as every surface shows it: the provider's status and date, the derived state and
  the current form link's expiry, and when the provider was last asked. Never the form URL."""
  derived = derive_verification_state(record, now)
  return {
    "status": derived["status"],
    "valid_until": derived["valid_until"],
    "state": derived["state"],
    "link_expires_at": derived["link_expires_at"],
    "checked_at": record["checked_at"] if record else None,
  }


def _provider_code(error: Exception) -> str:
  """The provider's own code, as on the signing doors: the log line names it."""
  return error.code if isinstance(error, PaymentProviderError) else "UNEXPECTED_ERROR"


def _provider_failure(error: Exception) -> OperationOutcome:
  retryable = isinstance(error, PaymentProviderError) and error.retryable
  return OperationOutcome(
    ok=False, code="PAYMENT_PROVIDER_UNAVAILABLE" if retryable else "PAYMENT_PROVIDER_REFUSED", details={"provider_code": _provider_code(error)}
  )


def _door_closed(reason: str) -> OperationOutcome:
  return OperationOutcome(ok=False, code="PAYMENTS_UNAVAILABLE", details={"reason": reason})


def _org_number_missing() -> OperationOutcome:
  return OperationOutcome(ok=False, code="PAYMENT_ORG_NUMBER_MISSING", details={"field": "org_number", "reason": "missing"})


async def refresh_company_verification(
  session: AsyncSession, provider: PaymentInitiationProvider, party: PaymentPartyContext, now: datetime | None = None
) -> None:
  """refreshCompanyVerification: ask the provider and store the answer, for the cron sweep (order_verification_sweep). Raises what the
  provider raised."""
  now = now or datetime.now(UTC)
  verification = await provider.get_company_verification(party)
  await record_verification_check(session, party["companyId"], status=verification["status"], valid_until=verification["validUntil"], checked_at=now)


async def get_company_payment_verification(ctx: OperationContext, *, refresh: bool = False, now: datetime | None = None) -> OperationOutcome:
  """getCompanyPaymentVerification: `{status, valid_until, state, link_expires_at, checked_at}`. The stored record answers when it is
  fresh (verification_needs_refresh: six hours, unless a form is out or `refresh` asks); otherwise the provider is asked and the record
  updated. A provider that does not answer leaves the last known record to speak; only with nothing on file is its failure the answer."""
  door = await order_switched_on.open_payments_door(ctx)
  if not door["ok"]:
    return _door_closed(door["reason"])
  return await _read_company_verification(ctx, door["provider"], refresh=refresh, now=now)


async def _read_company_verification(
  ctx: OperationContext, provider: PaymentInitiationProvider, *, refresh: bool = False, now: datetime | None = None
) -> OperationOutcome:
  """The read behind get_company_payment_verification, for a caller that has opened the door already."""
  party = await company_party(ctx.session, ctx.company_id)
  if party is None:
    return _org_number_missing()
  now = now or datetime.now(UTC)
  # The stored record is a cache of the provider's answer: a store that cannot be read or written never stands between the caller and
  # the answer.
  record: dict[str, Any] | None = None
  try:
    record = await read_verification_record(ctx.session, ctx.company_id)
  except Exception as error:
    ctx.log.warning("payments verification record not read; asking the provider", error=_logged(error))
  if not verification_needs_refresh(record, now, refresh):
    return OperationOutcome(ok=True, data=_view(record, now))
  try:
    answer = await provider.get_company_verification(party)
  except Exception as error:
    if record is None:
      return _provider_failure(error)
    ctx.log.warning("payments verification not refreshed; answering the stored record", code=_provider_code(error))
    return OperationOutcome(ok=True, data=_view(record, now))
  status, valid_until = answer["status"], answer["validUntil"]
  try:
    await record_verification_check(ctx.session, ctx.company_id, status=status, valid_until=valid_until, checked_at=now)
  except Exception as error:
    ctx.log.warning("payments verification record not stored", error=_logged(error))
  # The record as it reads once the provider's answer is in: the link fields stay, the answer replaces the status.
  link = record or {"link_created_at": None, "link_expires_at": None, "handed_off_at": None}
  return OperationOutcome(ok=True, data=_view({**link, "status": status, "valid_until": valid_until, "checked_at": iso_ms(now)}, now))


def _person(user_id: UUID | str) -> UUID | None:
  """started_by references users: a machine door's placeholder actor is not a person."""
  try:
    return UUID(str(user_id))
  except ValueError:
    return None


async def start_company_payment_verification(ctx: OperationContext, *, handoff: bool = False, now: datetime | None = None) -> OperationOutcome:
  """startCompanyPaymentVerification: create a verification form at the provider and remember the link: `{url, expires_at, state}`. The
  URL is the hosted form, shown or handed to a person once and never logged. The state is then form_open (or awaiting_signatory with
  `handoff`: the link goes to a firmatecknare, not to the person at the screen) until the provider answers valid or the 24 hours pass."""
  door = await order_switched_on.open_payments_door(ctx)
  if not door["ok"]:
    return _door_closed(door["reason"])
  party = await company_party(ctx.session, ctx.company_id)
  if party is None:
    return _org_number_missing()
  now = now or datetime.now(UTC)
  try:
    url = (await door["provider"].start_company_verification(party))["url"]
  except Exception as error:
    return _provider_failure(error)
  # The form exists at the provider now: the person gets its link even when the record cannot be read or written, and the state is
  # derived from the link just created, never from a read-back of an older one.
  prior: dict[str, Any] | None = None
  try:
    prior = await read_verification_record(ctx.session, ctx.company_id)
    await record_verification_link(ctx.session, ctx.company_id, url=url, created_at=now, started_by=_person(ctx.user_id), handed_off=handoff)
  except Exception as error:
    ctx.log.warning("payments verification link not stored", error=_logged(error))
  created_at, expires_at = iso_ms(now), verification_link_expires_at(now)
  record = {
    "status": prior["status"] if prior else "unknown",
    "valid_until": prior["valid_until"] if prior else None,
    "link_created_at": created_at,
    "link_expires_at": expires_at,
    "handed_off_at": created_at if handoff else None,
  }
  return OperationOutcome(ok=True, data={"url": url, "expires_at": expires_at, "state": derive_verification_state(record, now)["state"]})
