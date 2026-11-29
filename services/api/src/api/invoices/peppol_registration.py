"""src/lib/invoices/peppol-registration.ts: Peppol receiving. Register a company's participant identifier at the
contracted Access Point so other parties can send e-invoices to it.

Provider-neutral: the transport does the SMP work, this module keeps the company-side record (`peppol_registrations`)
truthful about it. Each write runs in a savepoint: Accounted's writes were separate PostgREST requests, so a refused
write failed alone.
"""

import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.dates import js_date_parse
from api.bookkeeping.rows import pg_error_code, pg_error_message, pg_row
from api.common.js_json import js_stringify
from api.common.js_regex import js_re
from api.common.port_stub import PortStub
from api.common.structured_errors import get_error_entry, has_error_entry
from api.common.zod import js_trim
from api.companies.entity_type import is_entity_type, uses_personnummer_as_org_number
from api.invoices.peppol_bis_billing import PEPPOL_BIS_BILLING_INVOICE_DOCUMENT_TYPE_ID, PEPPOL_BIS_BILLING_PROFILE_ID
from api.invoices.peppol_transport import (
  PeppolBusinessCard,
  PeppolDocumentTypeRegistration,
  PeppolParticipant,
  PeppolRecipientRegistrationInput,
  PeppolTransport,
  PeppolTransportError,
)
from api.settings import settings

PEPPOL_BIS_BILLING_CREDIT_NOTE_DOCUMENT_TYPE_ID = (
  "urn:oasis:names:specification:ubl:schema:xsd:CreditNote-2::CreditNote##urn:cen.eu:en16931:2017#compliant#urn:fdc:peppol.eu:2017:poacc:billing:3.0::2.1"
)

# What a receiving company advertises: BIS Billing 3 invoices and credit notes.
PEPPOL_RECEIVING_DOCUMENT_TYPES: tuple[PeppolDocumentTypeRegistration, ...] = (
  PeppolDocumentTypeRegistration(process_id=PEPPOL_BIS_BILLING_PROFILE_ID, document_type_id=PEPPOL_BIS_BILLING_INVOICE_DOCUMENT_TYPE_ID),
  PeppolDocumentTypeRegistration(process_id=PEPPOL_BIS_BILLING_PROFILE_ID, document_type_id=PEPPOL_BIS_BILLING_CREDIT_NOTE_DOCUMENT_TYPE_ID),
)

type PeppolRegistrationStatus = Literal["pending", "registered", "failed", "deregistered"]
# A peppol_registrations row as PostgREST's JSON carried it (pg_row): PeppolRegistrationRow. `last_error` is the raw
# text of the last failure, for logs and ops, never shown to users; `last_error_code` the stable code behind it, always
# an error-registry code: the transport code when the registry knows it and it carries a verdict of its own, else the
# verdict (PEPPOL_REGISTRATION_REJECTED or _FAILED). The UI translates it and offers a retry only when the entry is
# retryable.
type PeppolRegistrationRow = dict[str, Any]

type ParticipantRefusalCode = Literal[
  "PEPPOL_REGISTRATION_ORG_NUMBER_REQUIRED", "PEPPOL_REGISTRATION_PERSONAL_NUMBER", "PEPPOL_REGISTRATION_COMPANY_NAME_REQUIRED"
]


@dataclass(frozen=True, slots=True)
class PeppolParticipantPreparation:
  """`ok` True carries the participant and the business card; False carries `code`."""

  ok: bool
  participant: PeppolParticipant | None = None
  business_card: PeppolBusinessCard | None = None
  code: ParticipantRefusalCode | None = None


def _refused(code: ParticipantRefusalCode) -> PeppolParticipantPreparation:
  return PeppolParticipantPreparation(ok=False, code=code)


_NON_DIGIT = js_re(r"\D")
_WHITESPACE = js_re(r"\s")
_CENTURY = js_re(r"^(19|20)")


def prepare_peppol_participant(company_settings: Mapping[str, Any]) -> PeppolParticipantPreparation:
  """Derive the participant (scheme 0007 + organisation number) and the Peppol Directory business card from the
  company settings (org_number, company_name, vat_number, city, country, optionally entity_type).
  Personnummer-based identifiers are refused: publishing one would put personal identity data in a public directory;
  they need a separately configured 0088 GLN. A form whose org number is the owner's personnummer is refused whatever
  the stored number looks like, the same rule the BIS Billing sender gate applies; an unknown or missing form falls
  through to the number-shape check."""
  entity_type = company_settings.get("entity_type")
  if is_entity_type(entity_type) and uses_personnummer_as_org_number(entity_type):
    return _refused("PEPPOL_REGISTRATION_PERSONAL_NUMBER")
  digits = _NON_DIGIT.sub("", company_settings.get("org_number") or "")
  # Twelve digits: an organisation number carries the 16 prefix, a personnummer its century (19/20) followed by the
  # birth month.
  if len(digits) == 12 and _CENTURY.search(digits) and int(digits[4]) < 2:
    return _refused("PEPPOL_REGISTRATION_PERSONAL_NUMBER")
  org_number = digits[2:] if len(digits) == 12 and digits.startswith("16") else digits
  if len(org_number) != 10:
    return _refused("PEPPOL_REGISTRATION_ORG_NUMBER_REQUIRED")
  # Same rule as the BIS Billing generator: an organisation number has its third digit >= 2; a personnummer has a
  # month (01-12) there.
  if int(org_number[2]) < 2:
    return _refused("PEPPOL_REGISTRATION_PERSONAL_NUMBER")
  raw_name = company_settings.get("company_name")
  company_name = js_trim(raw_name) if raw_name is not None else None
  if not company_name:
    return _refused("PEPPOL_REGISTRATION_COMPANY_NAME_REQUIRED")

  city = company_settings.get("city")
  vat_number = company_settings.get("vat_number")
  return PeppolParticipantPreparation(
    ok=True,
    participant=PeppolParticipant(scheme="0007", identifier=org_number),
    business_card=PeppolBusinessCard(
      company_name=company_name,
      country_code=(company_settings.get("country") or "SE").upper()[:2],
      geographical_information=(js_trim(city) if city is not None else None) or None,
      vat_number=(_WHITESPACE.sub("", vat_number) if vat_number is not None else None) or None,
      org_number=org_number,
    ),
  )


@dataclass(frozen=True, slots=True)
class PeppolParticipantEligibility:
  ok: bool
  code: ParticipantRefusalCode | None


def describe_peppol_participant_eligibility(company_settings: Mapping[str, Any]) -> PeppolParticipantEligibility:
  """Read-side view of prepare_peppol_participant: can this company be a Peppol participant at all, and if not, why.
  Sending and receiving both identify the company by this participant id, so the access request refuses a company that
  is not eligible and the settings page says why before offering it."""
  prepared = prepare_peppol_participant(company_settings)
  return PeppolParticipantEligibility(ok=True, code=None) if prepared.ok else PeppolParticipantEligibility(ok=False, code=prepared.code)


LIVE_STATUSES: tuple[PeppolRegistrationStatus, ...] = ("pending", "registered")

# A pending row older than this is a crashed or timed-out attempt, not a call in flight: the connector gives up after
# 50 s and the route after 90 s.
PEPPOL_PENDING_STALE_MS = 5 * 60 * 1000


def _now_ms() -> float:
  return time.time() * 1000


def is_stale_peppol_pending(row: Mapping[str, Any], now: float | None = None) -> bool:
  """A pending registration row untouched for more than PEPPOL_PENDING_STALE_MS; `now` in epoch milliseconds. The row's
  updated_at is PostgREST's text (Date.parse), or the column's datetime for a row read straight from the table."""
  if row.get("status") != "pending":
    return False
  updated_at = row.get("updated_at")
  if isinstance(updated_at, datetime):
    parsed: float | None = updated_at.timestamp() * 1000
  else:
    parsed = js_date_parse(updated_at) if isinstance(updated_at, str) else None
  return parsed is not None and (_now_ms() if now is None else now) - parsed > PEPPOL_PENDING_STALE_MS


# Hosted verdicts on the identifier itself (packages/connect-contract): retrying the same registration cannot change
# them, whatever the envelope's retryable flag says.
PERMANENT_TRANSPORT_CODES = frozenset(
  {
    "CONNECTOR_PEPPOL_PARTICIPANT_NOT_ALLOWED",
    "CONNECTOR_PEPPOL_PARTICIPANT_TAKEN",
    "CONNECTOR_PEPPOL_PARTICIPANT_PUBLISHED_ELSEWHERE",
    "CONNECTOR_QUOTA_EXCEEDED",
    "PEPPOL_REGISTRATION_CAP_REACHED",
    "PEPPOL_RECEIVING_UNSUPPORTED",
  }
)

# Hosted codes that already exist as registration result codes: pass them through 1:1.
PASSTHROUGH_TRANSPORT_CODES = frozenset({"PEPPOL_REGISTRATION_CAP_REACHED", "PEPPOL_RECEIVING_UNSUPPORTED"})

# Hosted answers that are transient whatever the envelope's retryable flag says: the hosted side is busy, mid-flight,
# or misconfigured, not refusing. A bare HTTP_404 belongs here too: every hosted 404 is a CONNECTOR_NOT_OWNED envelope,
# so a bare one means the connector URL never reached the route.
TRANSIENT_TRANSPORT_CODES = frozenset(
  {
    "CONNECTOR_PEPPOL_REGISTRATION_IN_PROGRESS",
    "CONNECTOR_RATE_LIMITED",
    "CONNECTOR_UPSTREAM_UNCONFIGURED",
    "CONNECTOR_LEDGER_FAILED",
    "CONNECTOR_UNREACHABLE",
    "HTTP_404",
  }
)

# The one transport answer meaning the hosted side does not hold the identifier for this key.
NOT_HELD_TRANSPORT_CODE = "CONNECTOR_NOT_OWNED"

_HTTP_CODE = js_re(r"^HTTP_\d+$")


def _persisted_error_code(transport_code: str | None, verdict: str) -> str:
  """What goes into last_error_code. The transport code is kept only when the registry has text for it AND the code
  is a verdict of its own: CONNECTOR_UPSTREAM_ERROR and HTTP_<n> are wrappers around whatever the access point said (a
  permanent Qvalia refusal arrives as UPSTREAM_ERROR), so storing them would show retry advice for a refusal.
  Everything else stores the verdict itself."""
  if not transport_code:
    return verdict
  if transport_code == "CONNECTOR_UPSTREAM_ERROR" or _HTTP_CODE.search(transport_code):
    return verdict
  return transport_code if has_error_entry(transport_code) else verdict


def can_retry_peppol_registration(row: Mapping[str, Any], now: float | None = None) -> bool:
  """Whether "try again" can change anything: a failed attempt (failed, or pending past the stale window) or a failed
  withdrawal on a live row, and a stored code whose registry entry is retryable. An unknown or missing code counts as
  retryable; a permanent verdict never offers the button."""
  failed_attempt = row.get("status") == "failed" or is_stale_peppol_pending(row, now)
  failed_withdrawal = row.get("status") == "registered" and row.get("last_error_code") is not None
  if not failed_attempt and not failed_withdrawal:
    return False
  code = row.get("last_error_code")
  if not code:
    return True
  entry = get_error_entry(code)
  return entry.retryable is True if entry is not None else True


@dataclass(frozen=True, slots=True)
class _TransportFailure:
  permanent: bool
  # The transport's stable code, None for non-transport errors (a DB write that failed).
  transport_code: str | None
  # The hosted detail text, for the API response's details.reason.
  detail: str | None
  # Composed raw text for last_error (logs and ops only).
  raw: str


def _describe_transport_failure(err: BaseException) -> _TransportFailure:
  if isinstance(err, PeppolTransportError):
    transport_code = err.code
    transient = transport_code is not None and transport_code in TRANSIENT_TRANSPORT_CODES
    return _TransportFailure(
      permanent=not transient and (not err.retryable or (transport_code is not None and transport_code in PERMANENT_TRANSPORT_CODES)),
      transport_code=transport_code,
      detail=err.detail,
      raw=": ".join(part for part in (err.message, err.detail) if part)[:500],
    )
  message = getattr(err, "message", None)
  return _TransportFailure(permanent=False, transport_code=None, detail=None, raw=(message if isinstance(message, str) else str(err))[:500])


_LEADING_INT = js_re(r"^[+-]?\d+")


def get_peppol_receiving_cap(raw: str | None = None) -> int | None:
  """How many companies may publish a receiving identifier through our provider account. The Qvalia partner contract
  is priced per tenant (10 to start), so the product refuses the eleventh instead of silently exceeding the contract.
  Unset or invalid means no cap (self-hosted with an own provider account). `raw` defaults to
  FORTKNOX_PEPPOL_RECEIVING_MAX_REGISTRATIONS, read at call time."""
  value = js_trim(settings.PEPPOL_RECEIVING_MAX_REGISTRATIONS if raw is None else raw)
  if not value:
    return None
  match = _LEADING_INT.search(value)  # Number.parseInt(raw, 10)
  if match is None:
    return None
  parsed = int(match[0])
  return parsed if parsed >= 0 else None


async def count_live_peppol_registrations(session: AsyncSession, provider: str) -> int:
  try:
    count = (
      await session.execute(text("SELECT count(*) FROM peppol_registrations WHERE provider = :p AND status IN ('pending', 'registered')"), {"p": provider})
    ).scalar_one()
  except DBAPIError as e:
    raise RuntimeError(f"Failed to count Peppol registrations: {pg_error_message(e)}") from e
  return int(count or 0)


async def get_peppol_registration(session: AsyncSession, company_id: UUID | str, provider: str) -> PeppolRegistrationRow | None:
  """The live registration for a company at a provider, else the most recent history row."""
  try:
    rows = await session.execute(
      text("""
        SELECT * FROM peppol_registrations WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND provider = :p
        ORDER BY updated_at DESC LIMIT 10
      """),
      {"c": str(company_id), "p": provider},
    )
  except DBAPIError as e:
    raise RuntimeError(f"Failed to read Peppol registration: {pg_error_message(e)}") from e
  registrations = [pg_row(row) for row in rows.mappings().all()]
  return next((row for row in registrations if row["status"] in LIVE_STATUSES), registrations[0] if registrations else None)


@dataclass(frozen=True, slots=True)
class PeppolRegistrationResult:
  """registerCompanyForPeppolReceiving's (and deregisterCompanyFromPeppolReceiving's) result: ok with the
  `registration` row, or a failure `code`. A transport verdict (PEPPOL_REGISTRATION_REJECTED, a verdict on the
  identifier: retrying cannot help; PEPPOL_REGISTRATION_FAILED, an operational problem: retry later) also carries
  `detail`, the hosted detail text, and `reason`, what the transport actually said (its code), which may differ from
  the registry code persisted on the row."""

  ok: bool
  registration: PeppolRegistrationRow | None = None
  code: str | None = None
  detail: str | None = None
  reason: str | None = None


def _document_types_json() -> list[dict[str, str]]:
  return [{"processId": t.process_id, "documentTypeId": t.document_type_id} for t in PEPPOL_RECEIVING_DOCUMENT_TYPES]


def _business_card_json(card: PeppolBusinessCard) -> dict[str, Any]:
  return {
    "companyName": card.company_name,
    "countryCode": card.country_code,
    "geographicalInformation": card.geographical_information,
    "vatNumber": card.vat_number,
    "orgNumber": card.org_number,
  }


def _iso_now() -> str:
  return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


_UPDATE_CASTS = {
  "registered_at": "timestamptz",
  "deregistered_at": "timestamptz",
  "business_card": "jsonb",
  "document_types": "jsonb",
}


async def _update_registration(session: AsyncSession, row_id: str, patch: Mapping[str, Any]) -> PeppolRegistrationRow | None:
  """UPDATE ... RETURNING * in a savepoint; a refused update raises the DBAPIError."""
  assignments = ", ".join(
    f"{column} = CAST(CAST(:{column} AS text) AS {_UPDATE_CASTS[column]})" if column in _UPDATE_CASTS else f"{column} = :{column}" for column in patch
  )
  bound = {column: (js_stringify(value) if _UPDATE_CASTS.get(column) == "jsonb" else value) for column, value in patch.items()}
  async with session.begin_nested():
    updated = (
      (
        await session.execute(
          text(f"UPDATE peppol_registrations SET {assignments} WHERE id = CAST(CAST(:row_id AS text) AS uuid) RETURNING *"), {**bound, "row_id": row_id}
        )
      )
      .mappings()
      .first()
    )
  return pg_row(updated) if updated is not None else None


async def _record_failure(session: AsyncSession, row_id: str, patch: Mapping[str, Any]) -> None:
  """The failure write the TS fired without reading its answer: a refused write leaves the row as it was."""
  try:
    await _update_registration(session, row_id, patch)
  except DBAPIError:
    pass


def _verdict_code(failure: _TransportFailure) -> str:
  return "PEPPOL_REGISTRATION_REJECTED" if failure.permanent else "PEPPOL_REGISTRATION_FAILED"


async def register_company_for_peppol_receiving(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, transport: PeppolTransport, company_settings: Mapping[str, Any]
) -> PeppolRegistrationResult:
  """Publish the company's identifier through the transport and record the outcome. The row is written as `pending`
  before the network call and finalized after it, so a crash mid-way leaves a visible pending row rather than a silent
  gap. A pending row older than PEPPOL_PENDING_STALE_MS is such a leftover: it is retired as failed and a fresh attempt
  runs."""
  register_recipient = getattr(transport, "register_recipient", None)
  if register_recipient is None:
    return PeppolRegistrationResult(ok=False, code="PEPPOL_RECEIVING_UNSUPPORTED")
  prepared = prepare_peppol_participant(company_settings)
  if not prepared.ok or prepared.participant is None or prepared.business_card is None:
    return PeppolRegistrationResult(ok=False, code=prepared.code)
  participant, business_card = prepared.participant, prepared.business_card

  existing = await get_peppol_registration(session, company_id, transport.provider)
  live = existing if existing is not None and existing["status"] in LIVE_STATUSES else None
  stale = live is not None and is_stale_peppol_pending(live)

  if live is not None and not stale:
    row_id = live["id"]
  else:
    # The cap is checked before anything is written, so a cap-reached answer leaves a stale row exactly as it was. The
    # stale row is still counted as live by the index, but its slot is this company's own: it is not held against the
    # retry.
    cap = get_peppol_receiving_cap()
    if cap is not None:
      live_count = await count_live_peppol_registrations(session, transport.provider)
      if live_count - (1 if stale else 0) >= cap:
        return PeppolRegistrationResult(ok=False, code="PEPPOL_REGISTRATION_CAP_REACHED")
    if live is not None:
      # The live-row unique index would block a new pending row, so the stale one is closed first; it stays as
      # history with the reason on it.
      try:
        await _update_registration(
          session,
          live["id"],
          {
            "status": "failed",
            "last_error": "Registration did not complete within 5 minutes; retired by a new attempt",
            "last_error_code": "PEPPOL_REGISTRATION_FAILED",
          },
        )
      except DBAPIError as e:
        raise RuntimeError(f"Failed to retire stale Peppol registration: {pg_error_message(e)}") from e
    try:
      async with session.begin_nested():
        inserted = (
          await session.execute(
            text("""
              INSERT INTO peppol_registrations (company_id, user_id, provider, participant_scheme, participant_identifier, status, business_card,
                                                document_types)
              VALUES (CAST(CAST(:c AS text) AS uuid), CAST(CAST(:u AS text) AS uuid), :p, :scheme, :identifier, 'pending', CAST(:card AS jsonb),
                      CAST(:types AS jsonb))
              RETURNING id
            """),
            {
              "c": str(company_id),
              "u": str(user_id),
              "p": transport.provider,
              "scheme": participant.scheme,
              "identifier": participant.identifier,
              "card": js_stringify(_business_card_json(business_card)),
              "types": js_stringify(_document_types_json()),
            },
          )
        ).scalar_one()
    except DBAPIError as e:
      if pg_error_code(e) == "23505":
        # A concurrent attempt (a double click, two tabs) holds the live row: the registration is in progress, not
        # broken, and the other request will finalize it.
        return PeppolRegistrationResult(ok=False, code="PEPPOL_REGISTRATION_FAILED", detail=None, reason="CONNECTOR_PEPPOL_REGISTRATION_IN_PROGRESS")
      raise RuntimeError(f"Failed to create Peppol registration: {pg_error_message(e)}") from e
    row_id = str(inserted)

  try:
    result = await register_recipient(
      PeppolRecipientRegistrationInput(
        participant=participant,
        business_card=business_card,
        document_types=list(PEPPOL_RECEIVING_DOCUMENT_TYPES),
        tenant_reference=str(company_id),
      )
    )
    try:
      registration = await _update_registration(
        session,
        row_id,
        {
          "status": "registered",
          "registered_at": _iso_now(),
          "deregistered_at": None,
          "provider_account_reference": result.provider_account_reference,
          "participant_scheme": participant.scheme,
          "participant_identifier": participant.identifier,
          "business_card": _business_card_json(business_card),
          "document_types": _document_types_json(),
          "last_error": None,
          "last_error_code": None,
        },
      )
    except DBAPIError as e:
      raise RuntimeError(f"Failed to finalize Peppol registration: {pg_error_message(e)}") from e
    if registration is None:
      raise RuntimeError("Failed to finalize Peppol registration: no row")
    return PeppolRegistrationResult(ok=True, registration=registration)
  except PortStub:
    raise
  except Exception as err:
    failure = _describe_transport_failure(err)
    code = failure.transport_code if failure.transport_code in PASSTHROUGH_TRANSPORT_CODES else _verdict_code(failure)
    reason = failure.transport_code if failure.transport_code is not None else code
    await _record_failure(
      session, row_id, {"status": "failed", "last_error": failure.raw, "last_error_code": _persisted_error_code(failure.transport_code, code)}
    )
    if code in PASSTHROUGH_TRANSPORT_CODES:
      return PeppolRegistrationResult(ok=False, code=code)
    return PeppolRegistrationResult(ok=False, code=code, detail=failure.detail, reason=reason)


async def _finalize_deregistered(session: AsyncSession, row_id: str, last_error: str | None, last_error_code: str | None) -> PeppolRegistrationRow:
  try:
    registration = await _update_registration(
      session,
      row_id,
      {"status": "deregistered", "deregistered_at": _iso_now(), "last_error": last_error, "last_error_code": last_error_code},
    )
  except DBAPIError as e:
    raise RuntimeError(f"Failed to record Peppol deregistration: {pg_error_message(e)}") from e
  if registration is None:
    raise RuntimeError("Failed to record Peppol deregistration: no row")
  return registration


async def deregister_company_from_peppol_receiving(session: AsyncSession, company_id: UUID | str, transport: PeppolTransport) -> PeppolRegistrationResult:
  """Withdraw the company's identifier from the Access Point and close its registration row."""
  unregister_recipient = getattr(transport, "unregister_recipient", None)
  if unregister_recipient is None:
    return PeppolRegistrationResult(ok=False, code="PEPPOL_RECEIVING_UNSUPPORTED")
  existing = await get_peppol_registration(session, company_id, transport.provider)
  if existing is None or existing["status"] not in LIVE_STATUSES:
    return PeppolRegistrationResult(ok=False, code="PEPPOL_REGISTRATION_NOT_FOUND")

  try:
    await unregister_recipient(PeppolParticipant(scheme=existing["participant_scheme"], identifier=existing["participant_identifier"]))
  except PortStub:
    raise
  except Exception as err:
    failure = _describe_transport_failure(err)
    if failure.transport_code == NOT_HELD_TRANSPORT_CODE:
      # The hosted side does not hold the identifier (a stale pending row, or one withdrawn out of band): the local row
      # is all that is left, so it is closed rather than kept live with a hidden error.
      registration = await _finalize_deregistered(session, existing["id"], failure.raw, failure.transport_code)
      return PeppolRegistrationResult(ok=True, registration=registration)
    code = "PEPPOL_RECEIVING_UNSUPPORTED" if failure.transport_code == "PEPPOL_RECEIVING_UNSUPPORTED" else _verdict_code(failure)
    reason = failure.transport_code if failure.transport_code is not None else code
    await _record_failure(session, existing["id"], {"last_error": failure.raw, "last_error_code": _persisted_error_code(failure.transport_code, code)})
    if code == "PEPPOL_RECEIVING_UNSUPPORTED":
      return PeppolRegistrationResult(ok=False, code=code)
    return PeppolRegistrationResult(ok=False, code=code, detail=failure.detail, reason=reason)

  registration = await _finalize_deregistered(session, existing["id"], None, None)
  return PeppolRegistrationResult(ok=True, registration=registration)
