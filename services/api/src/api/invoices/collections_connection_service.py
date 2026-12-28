"""Port of src/lib/collections/connection-service.ts: the company's collections connection. Consent, onboarding, the provider's
terms, signature, status, settings and ending it.

Order of events, so nothing about the company leaves the app before an admin has read the terms and agreed:
  1. record_consent: a row in connecting / not_started, no provider call.
  2. submit_onboarding: the company, know-your-customer answers and rules go to the provider; when its terms are the version the
     admin consented to, they are accepted at once with that consent.
  3. accept_terms: only when the provider presents another version.
  4. start_signature: a firmatecknare signs at the provider.
  5. the status poll (refresh_connection, also the sync cron) follows the provider's review until the connection is active.

Gating (kill switch, pilot, capability, admin) is the caller's: collections_flags and the route. Every provider call carries an
idempotency key built from the row id, so a retry after a timeout replays instead of repeating; a write whose body changes gets a
new key. What was written before a provider call is committed before it (collections_service_deps.land).
"""

import hashlib
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Literal

import structlog
from pydantic import BaseModel
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.account_validation import find_unresolvable_accounts
from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.common.dates import today_iso_stockholm
from api.common.invariants.org_number import normalize_org_number
from api.common.js_error import js_slice
from api.common.js_json import js_stringify, to_js_value
from api.common.js_regex import js_re
from api.common.observability.redact import iso_string
from api.common.zod import js_trim
from api.companies.entity_type import resolve_company_entity_type, uses_personnummer_as_org_number
from api.companies.org_number import effective_org_number
from api.invoices.collections_activation_form import (
  FieldErrors,
  PayoutOption,
  find_payout_option,
  is_email,
  normalize_vat_number,
  payout_options,
  validate_booking_accounts,
  validate_company_step,
  validate_kyc_step,
  validate_rules_step,
)
from api.invoices.collections_adapters import collections_adapter_for
from api.invoices.collections_batch import COLLECTIONS_BATCH_TYPE
from api.invoices.collections_catalogue import get_collections_provider
from api.invoices.collections_connection import (
  failure_patch,
  is_lost_application,
  load_collection_obligations,
  load_live_connection,
  lost_application_patch,
  snapshot_patch,
)
from api.invoices.collections_errors import (
  COLLECTIONS_CONNECTION_EXISTS,
  COLLECTIONS_CONNECTION_NOT_FOUND,
  COLLECTIONS_CONNECTION_STEP,
  COLLECTIONS_DISABLED,
  COLLECTIONS_DISCONNECT_BLOCKED,
  COLLECTIONS_ORG_NUMBER_MISSING,
  COLLECTIONS_PAYOUT_ACCOUNT_INVALID,
  COLLECTIONS_PROVIDER_UNAVAILABLE,
  COLLECTIONS_TERMS_CHANGED,
  COLLECTIONS_UNAVAILABLE,
  CollectionsError,
)
from api.invoices.collections_flags import CollectionsEnv, has_collection_obligations, read_collections_env
from api.invoices.collections_port import Answer, CollectionsAdapter, CollectionsRoute
from api.invoices.collections_registry import choose_collections_route
from api.invoices.collections_rows import Row, insert_row, read_row, read_rows, table_of, update_rows
from api.invoices.collections_service_deps import AdapterFor, call_context, land
from api.models.agent import PendingOperation
from api.models.platform import CollectionConnection
from api.money import round_ore
from api.onboarding import service as onboarding_service

_log = structlog.get_logger("collections/connection")

_CONNECTIONS = table_of(CollectionConnection)
_OPERATIONS = table_of(PendingOperation)
_WHITESPACE = js_re(r"\s")

NEW_CONNECTION_AUTO_BOOK = {"auto_book_collected_payments": False, "auto_book_settlements": False}
"""What a new connection starts with for automatic booking: off, both for the payments the provider collected and for payouts. Every
booking then waits for a person in Att göra and Avräkningar until the company turns automatic booking on under Bokföring. Whether on
may be the default is the accountant's decision (sign-off item); until then a new connection books nothing by itself. The column
defaults (false) say the same."""


@dataclass(frozen=True, slots=True)
class ConnectionActor:
  user_id: str
  # Name or e-mail, sent to the provider as who consented or accepted.
  name: str
  email: str | None


@dataclass(frozen=True, slots=True)
class ConnectionServiceDeps:
  session: AsyncSession
  company_id: str
  # None: the system (the sync cron).
  actor: ConnectionActor | None
  env: CollectionsEnv | None = None
  adapter_for: AdapterFor | None = None
  provider: Callable[[CollectionsRoute], Awaitable[Mapping[str, Any] | None]] | None = None
  is_sandbox: Callable[[AsyncSession, Any], Awaitable[bool]] | None = None
  now: Callable[[], datetime] | None = None


class ActivationValidationError(Exception):
  """Field errors the route answers as a validation error (keys, worded by the browser)."""

  def __init__(self, errors: FieldErrors) -> None:
    super().__init__("Activation form invalid")
    self.errors = errors


def _failure(code: str, message: str | None = None) -> CollectionsError:
  return CollectionsError(message or code, code=code, retryable=False)


def _person(deps: ConnectionServiceDeps, what: str) -> ConnectionActor:
  if deps.actor is None:
    raise RuntimeError(f"{what} needs a person")
  return deps.actor


def _now(deps: ConnectionServiceDeps) -> datetime:
  return deps.now() if deps.now else datetime.now(UTC)


def _iso(stored: str) -> str:
  """A stored timestamptz as Date.toISOString writes it."""
  return iso_string(datetime.fromisoformat(stored))


def _plain(body: Any, *, given_only: bool = False) -> dict[str, Any]:
  return body.model_dump(exclude_unset=given_only) if isinstance(body, BaseModel) else dict(body)


def _sorted_keys(value: Any) -> Any:
  if isinstance(value, dict):
    return {key: _sorted_keys(value[key]) for key in sorted(value)}
  return [_sorted_keys(v) for v in value] if isinstance(value, list) else value


def connection_idempotency_key(row_id: str, operation: str, body: Mapping[str, Any] | None = None) -> str:
  """`<row id>:<operation>`, plus a digest of the body when the same operation may legitimately be sent again with other content (a
  corrected application, other settings): the same content replays, new content is a new request instead of an idempotency
  mismatch."""
  if body is None:
    return f"{row_id}:{operation}"
  digest = hashlib.sha256(js_stringify(_sorted_keys(to_js_value(dict(body)))).encode()).hexdigest()[:16]
  return f"{row_id}:{operation}:{digest}"


def _adapter_for(deps: ConnectionServiceDeps, route: CollectionsRoute) -> CollectionsAdapter | None:
  return (deps.adapter_for or collections_adapter_for)(route)


def _require_adapter(deps: ConnectionServiceDeps, row: Row) -> CollectionsAdapter:
  adapter = _adapter_for(deps, row["route"])
  if adapter is None:
    raise _failure(COLLECTIONS_UNAVAILABLE)
  return adapter


async def _require_live(deps: ConnectionServiceDeps) -> Row:
  row = await load_live_connection(deps.session, deps.company_id)
  if row is None:
    raise _failure(COLLECTIONS_CONNECTION_NOT_FOUND)
  return row


async def _write_row(deps: ConnectionServiceDeps, row: Row, patch: Mapping[str, Any]) -> Row:
  """Update the row and read it back. Every write names its actor (NULL = the system), which the audit trigger records."""
  values = {**patch, "user_id": deps.actor.user_id if deps.actor else None}
  try:
    async with deps.session.begin_nested():
      [written] = await update_rows(
        deps.session, CollectionConnection, values, _CONNECTIONS.c.id == row["id"], _CONNECTIONS.c.company_id == str(deps.company_id)
      )
  except DBAPIError as error:
    message = pg_error_message(error)
    if "COLLECTIONS_DISCONNECT_BLOCKED" in message:
      raise _failure(COLLECTIONS_DISCONNECT_BLOCKED) from error
    if re.search("cannot be reopened", message):
      raise _failure(COLLECTIONS_CONNECTION_STEP) from error
    raise
  return written


async def _with_provider[T](deps: ConnectionServiceDeps, row: Row, call: Callable[[], Awaitable[T]]) -> T:
  """Record the outcome of a provider call on the row's run record, then raise a failure again."""
  await land(deps.session)
  try:
    return await call()
  except CollectionsError as error:
    try:
      await _write_row(deps, row, failure_patch(row, code=error.code, retryable=error.retryable, now=_now(deps)))
    except Exception:
      _log.exception("failed to record a provider failure on the connection", connectionId=row["id"])
    raise


async def _apply_snapshot(deps: ConnectionServiceDeps, row: Row, snapshot: Answer, extra: Mapping[str, Any] | None = None) -> Row:
  return await _write_row(deps, row, {**snapshot_patch(row, snapshot, _now(deps)), **(extra or {})})


async def _person_name(session: AsyncSession, user_id: str) -> str:
  profile = await read_row(session, "SELECT full_name, email FROM profiles WHERE id = CAST(:u AS uuid)", u=user_id)
  return next((name for key in ("full_name", "email") if (name := js_trim((profile or {}).get(key) or ""))), user_id)


# ── What the company brings to an application ────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ActivationCompany:
  name: str
  org_number: str | None
  entity_type: str
  # Enskild firma: applies as a business (sole_trader) under its org number, which is the owner's personnummer; nothing else about
  # the owner is asked.
  sole_trader: bool
  address_line1: str | None
  address_line2: str | None
  postal_code: str | None
  city: str | None
  email: str | None
  phone: str | None
  vat_registered: bool
  vat_number: str | None


@dataclass(frozen=True, slots=True)
class ActivationContext:
  company: ActivationCompany
  payout_options: list[PayoutOption]
  # The bank account customer invoices in SEK pay to, preselected.
  default_payout_cash_account_id: str | None


async def load_activation_context(session: AsyncSession, company_id: Any) -> ActivationContext:
  c = str(company_id)
  company = await read_row(session, "SELECT name, org_number, entity_type FROM companies WHERE id = CAST(:c AS uuid)", c=c) or {}
  settings = (
    await read_row(
      session,
      """
      SELECT entity_type, company_name, org_number, address_line1, address_line2, postal_code, city, email, phone, vat_registered, vat_number
        FROM company_settings WHERE company_id = CAST(:c AS uuid)
      """,
      c=c,
    )
    or {}
  )
  accounts = await read_rows(
    session,
    """
    SELECT id, name, ledger_account, enabled, bankgiro, plusgiro, clearing_number, account_number
      FROM cash_accounts WHERE company_id = CAST(:c AS uuid) ORDER BY is_primary DESC, ledger_account
    """,
    c=c,
  )
  default = await read_row(session, "SELECT cash_account_id FROM invoice_payee_defaults WHERE company_id = CAST(:c AS uuid) AND currency = 'SEK'", c=c)
  hint = company.get("entity_type")
  entity_type = await resolve_company_entity_type(session, c, hint if hint is not None else settings.get("entity_type"))
  options = payout_options(accounts)
  default_id = default["cash_account_id"] if default else None
  if not any(o.cash_account_id == default_id for o in options):
    default_id = options[0].cash_account_id if options else None
  return ActivationContext(
    company=ActivationCompany(
      name=js_trim(settings.get("company_name") or company.get("name") or ""),
      org_number=normalize_org_number(effective_org_number(settings.get("org_number"), company.get("org_number"))),
      entity_type=entity_type,
      sole_trader=uses_personnummer_as_org_number(entity_type),
      address_line1=settings.get("address_line1"),
      address_line2=settings.get("address_line2"),
      postal_code=settings.get("postal_code"),
      city=settings.get("city"),
      email=settings.get("email"),
      phone=settings.get("phone"),
      vat_registered=settings.get("vat_registered") is True,
      vat_number=settings.get("vat_number"),
    ),
    payout_options=options,
    default_payout_cash_account_id=default_id,
  )


def activation_view(context: ActivationContext) -> dict[str, Any]:
  """The context as the settings page reads it (its prefill)."""
  company = context.company
  return {
    "company": {
      "name": company.name,
      "orgNumber": company.org_number,
      "entityType": company.entity_type,
      "soleTrader": company.sole_trader,
      "addressLine1": company.address_line1,
      "addressLine2": company.address_line2,
      "postalCode": company.postal_code,
      "city": company.city,
      "email": company.email,
      "phone": company.phone,
      "vatRegistered": company.vat_registered,
      "vatNumber": company.vat_number,
    },
    "payoutOptions": [
      {"cashAccountId": o.cash_account_id, "kind": o.kind, "number": o.number, "ledgerAccount": o.ledger_account, "accountName": o.account_name}
      for o in context.payout_options
    ],
    "defaultPayoutCashAccountId": context.default_payout_cash_account_id,
  }


# ── 1. Consent ───────────────────────────────────────────────────────────────────────────────────────────────


async def record_consent(deps: ConnectionServiceDeps, body: Any) -> Row:
  """The admin has read the provider's terms (the catalogue's version) and agreed to share customer data: create the connection
  row. No provider call. The route has already passed the 'activation' start gate."""
  actor = _person(deps, "record_consent")
  given = _plain(body)
  if await load_live_connection(deps.session, deps.company_id):
    raise _failure(COLLECTIONS_CONNECTION_EXISTS)

  env = deps.env or read_collections_env()
  sandbox = await (deps.is_sandbox or onboarding_service.is_sandbox_company)(deps.session, deps.company_id)
  route = choose_collections_route(sandbox=sandbox, fake_adapter_requested=env["fakeAdapterRequested"])
  if _adapter_for(deps, route) is None:
    raise _failure(COLLECTIONS_UNAVAILABLE)

  entry = await (deps.provider or get_collections_provider)(route)
  # Nothing to consent to without the provider's terms; a provider that cannot approve steps is not offered at all.
  if not entry or not entry["provider"]["termsVersion"]:
    raise _failure(COLLECTIONS_PROVIDER_UNAVAILABLE)
  provider = entry["provider"]
  if not entry["features"]["stepApprovalAction"]:
    raise _failure(COLLECTIONS_DISABLED)
  if given["termsVersion"] != provider["termsVersion"] or given["dpaVersion"] != provider["dpaVersion"]:
    raise _failure(COLLECTIONS_TERMS_CHANGED)

  try:
    async with deps.session.begin_nested():
      return await insert_row(
        deps.session,
        CollectionConnection,
        {
          "company_id": str(deps.company_id),
          "user_id": actor.user_id,
          "route": route,
          "provider_ref": provider["ref"],
          "display_name": provider["displayName"],
          "state": "connecting",
          "sub_status": "not_started",
          "catalogue_terms_version": provider["termsVersion"],
          "dpa_version": provider["dpaVersion"],
          "consented_by": actor.user_id,
          "consented_at": iso_string(_now(deps)),
          **NEW_CONNECTION_AUTO_BOOK,
        },
      )
  except DBAPIError as error:
    if pg_error_code(error) == "23505":
      raise _failure(COLLECTIONS_CONNECTION_EXISTS) from error
    raise


# ── 2. The application ───────────────────────────────────────────────────────────────────────────────────────


def _described(kyc: Mapping[str, Any], flag: str) -> dict[str, Any]:
  yes = kyc[flag] is True
  return {flag: yes, f"{flag}Description": kyc[f"{flag}Description"] if yes else None}


def build_onboarding_request(
  *, row: Row, body: Mapping[str, Any], context: ActivationContext, consented_by_name: str, require_ladder_choice: bool, now: datetime
) -> tuple[dict[str, Any], PayoutOption]:
  """Validate the form against the company and build the provider request; the payout account it names with it."""
  creditor, given, kyc, rules = context.company, body["company"], body["kyc"], body["rules"]
  if not creditor.org_number:
    raise _failure(COLLECTIONS_ORG_NUMBER_MISSING)

  steps = {
    "company": validate_company_step(given),
    "kyc": validate_kyc_step(kyc),
    "rules": validate_rules_step(rules, today=today_iso_stockholm(now), require_ladder_choice=require_ladder_choice),
  }
  errors: FieldErrors = {f"{step}.{name}": key for step, found in steps.items() for name, key in found.items()}
  if errors:
    raise ActivationValidationError(errors)

  choice = given["payout"]
  payout = find_payout_option(context.payout_options, cash_account_id=choice["cashAccountId"], kind=choice["kind"]) if choice else None
  if payout is None:
    raise _failure(COLLECTIONS_PAYOUT_ACCOUNT_INVALID)

  request: dict[str, Any] = {
    "consent": {
      "termsVersion": row["catalogue_terms_version"],
      "dpaVersion": row["dpa_version"],
      "consentedByName": js_slice(consented_by_name, 200),
      "consentedAt": _iso(row["consented_at"]),
    },
    "creditor": {
      "kind": "sole_trader" if creditor.sole_trader else "company",
      "name": js_trim(given["name"]),
      "orgNumber": creditor.org_number,
      # An enskild firma onboards as a business with its ten-digit org number (the collections provider, 2026-10-07): nothing
      # beyond it is asked about the owner or sent.
      "personalNumber": None,
      "vatRegistered": given["vatRegistered"],
      "vatNumber": normalize_vat_number(given["vatNumber"]) if given["vatRegistered"] and given["vatNumber"] else None,
      "email": js_trim(given["email"]),
      "phone": js_trim(given["phone"] or "") or None,
      "address": {
        "line1": js_trim(given["addressLine1"]),
        "line2": js_trim(given["addressLine2"] or "") or None,
        "postalCode": _WHITESPACE.sub("", given["postalCode"]),
        "city": js_trim(given["city"]),
        "countryCode": "SE",
      },
      "payout": {"kind": payout.kind, "number": payout.number},
    },
    # Every yes/no is answered here: validate_kyc_step refused a None above.
    "kyc": {
      "businessDescription": js_trim(kyc["businessDescription"]),
      **_described(kyc, "invoicesAbroad"),
      **_described(kyc, "pep"),
      **_described(kyc, "sanctions"),
    },
    "settings": _provider_settings(round_ore(rules["minimumAmount"]), delivery_enabled=False),
  }
  return {**request, "idempotencyKey": connection_idempotency_key(row["id"], "onboard", request)}, payout


def _provider_settings(minimum_amount: Any, *, delivery_enabled: bool) -> dict[str, Any]:
  """The rules the provider holds itself. Both approvals stay locked on in every write."""
  return {
    "approveBeforeLegalAction": True,
    "approveBeforeCollectionNotice": True,
    "minimumAmount": minimum_amount,
    "deliveryEnabled": delivery_enabled,
  }


def _interest_columns(late_interest: Mapping[str, Any] | None) -> dict[str, Any]:
  return {
    "late_interest_percent": round_ore(late_interest["percent"]) if late_interest else None,
    "late_interest_agreed_since": late_interest["agreedSince"] if late_interest else None,
  }


def _ladder_columns(mode: Literal["off", "staged"], actor: ConnectionActor, now: datetime) -> dict[str, Any]:
  """Who chose the daily batch is who it is staged under (collections_autopilot)."""
  staged = mode == "staged"
  return {
    "ladder_mode": mode,
    "ladder_enabled_by": actor.user_id if staged else None,
    "ladder_enabled_at": iso_string(now) if staged else None,
  }


async def submit_onboarding(deps: ConnectionServiceDeps, body: Any) -> Row:
  """Send the application. The rules are stored on the row first (they are the company's whatever the provider answers), then the
  provider is called. A failure the provider may still finish (timeout, in flight) leaves the row submitted and the status poll
  picks the result up, or hands the form back when the provider still holds nothing ten minutes on (is_lost_application); any other
  failure clears submitted_at so the admin can correct and send again."""
  actor = _person(deps, "submit_onboarding")
  form = _plain(body)
  rules = form["rules"]
  env = deps.env or read_collections_env()
  row = await _require_live(deps)
  if row["state"] != "connecting" or row["sub_status"] != "not_started" or row["connection_handle"]:
    raise _failure(COLLECTIONS_CONNECTION_STEP)
  # The reminder batch exists only where its flag is on; elsewhere the choice is "I send from each invoice" and the page does not
  # offer it.
  if rules["ladderMode"] == "staged" and not env["ladderEnabled"]:
    raise _failure(COLLECTIONS_DISABLED)
  adapter = _require_adapter(deps, row)

  now = _now(deps)
  chosen_mode = rules["ladderMode"] if rules["ladderMode"] is not None else None if env["ladderEnabled"] else "off"
  request, payout = build_onboarding_request(
    row=row,
    body={**form, "rules": {**rules, "ladderMode": chosen_mode}},
    context=await load_activation_context(deps.session, deps.company_id),
    consented_by_name=await _person_name(deps.session, row["consented_by"]),
    require_ladder_choice=True,
    now=now,
  )

  row = await _write_row(
    deps,
    row,
    {
      "minimum_amount": round_ore(rules["minimumAmount"]),
      "default_start_step": rules["defaultStartStep"],
      "reminder_fee_terms_since": rules["reminderFeeTermsSince"],
      **_interest_columns(rules["lateInterest"]),
      **_ladder_columns(rules["ladderMode"] or "off", actor, now),
      "payout_account": payout.ledger_account,
      "submitted_at": iso_string(now),
    },
  )
  context = call_context(deps.company_id, row)
  try:
    snapshot = await _with_provider(deps, row, lambda: adapter.onboard(context, request))
  except CollectionsError as error:
    if not error.retryable:
      await _write_row(deps, await load_live_connection(deps.session, deps.company_id) or row, {"submitted_at": None})
    raise
  return await _accept_consented_terms(deps, await _apply_snapshot(deps, row, snapshot))


def _presented_version(row: Row) -> str | None:
  terms = row["provider_terms"]
  return terms["version"] if terms else None


async def _accept_consented_terms(deps: ConnectionServiceDeps, row: Row) -> Row:
  """When the provider asks for the very terms version the admin consented to before anything was sent, accept it with that consent,
  so the admin is not asked twice for the same text. Another version waits for accept_terms."""
  if row["sub_status"] != "awaiting_terms" or _presented_version(row) != row["catalogue_terms_version"]:
    return row
  return await _send_terms_acceptance(deps, row, row["catalogue_terms_version"], accepted_by=row["consented_by"], accepted_at=row["consented_at"])


async def _send_terms_acceptance(deps: ConnectionServiceDeps, row: Row, version: str, *, accepted_by: str, accepted_at: str) -> Row:
  adapter = _require_adapter(deps, row)
  # Stored first: the record of who accepted which version and when is the company's, and a retry re-sends exactly these values
  # under the same key.
  if row["terms_version"] != version:
    row = await _write_row(deps, row, {"terms_version": version, "terms_accepted_by": accepted_by, "terms_accepted_at": accepted_at})
  accepted_by_name = await _person_name(deps.session, row["terms_accepted_by"] or accepted_by)
  request = {
    "idempotencyKey": connection_idempotency_key(row["id"], f"terms:{version}"),
    "termsVersion": version,
    "acceptedByName": js_slice(accepted_by_name, 200),
    "acceptedAt": _iso(row["terms_accepted_at"] or accepted_at),
  }
  context = call_context(deps.company_id, row)
  return await _apply_snapshot(deps, row, await _with_provider(deps, row, lambda: adapter.accept_terms(context, request)))


# ── 3. Terms, 4. signature ───────────────────────────────────────────────────────────────────────────────────


async def accept_terms(deps: ConnectionServiceDeps, body: Any) -> Row:
  """Accept the version of the provider's terms it presents now (a version other than the one consented to)."""
  actor = _person(deps, "accept_terms")
  version = _plain(body)["termsVersion"]
  row = await _require_live(deps)
  if not row["connection_handle"] or row["sub_status"] != "awaiting_terms":
    raise _failure(COLLECTIONS_CONNECTION_STEP)
  if _presented_version(row) != version:
    raise _failure(COLLECTIONS_TERMS_CHANGED)
  retry = row["terms_version"] == version and row["terms_accepted_by"] and row["terms_accepted_at"]
  return await _send_terms_acceptance(
    deps,
    row,
    version,
    accepted_by=row["terms_accepted_by"] if retry else actor.user_id,
    accepted_at=row["terms_accepted_at"] if retry else iso_string(_now(deps)),
  )


async def start_signature(deps: ConnectionServiceDeps, body: Any, *, redirect_url: str, language: str) -> dict[str, Any]:
  """Start the signature at the provider: the admin signs now (signUrl, opened in a new tab) or the provider mails the link to a
  firmatecknare. The same request on the same day replays the same signing session. Answers {connection, signUrl (None when the
  provider mailed the link), signers}."""
  actor = _person(deps, "start_signature")
  form = _plain(body)
  row = await _require_live(deps)
  if not row["connection_handle"] or row["sub_status"] != "awaiting_signature":
    raise _failure(COLLECTIONS_CONNECTION_STEP)
  signer_email = form["signerEmail"] if form["sendToSigner"] else actor.email
  if not signer_email or not is_email(signer_email):
    raise _failure(COLLECTIONS_CONNECTION_STEP, "no signer e-mail")
  adapter = _require_adapter(deps, row)
  request = {"signerEmail": signer_email, "sendToSigner": form["sendToSigner"], "redirectUrl": redirect_url, "language": language}
  key = connection_idempotency_key(row["id"], "signature", {**request, "day": today_iso_stockholm(_now(deps))})
  started = await _with_provider(deps, row, lambda: adapter.start_signature(call_context(deps.company_id, row), {**request, "idempotencyKey": key}))
  # Read the status back: signing may already have moved the activation on.
  connection = row
  try:
    connection = await refresh_connection(deps)
  except Exception as error:
    _log.warning("status read after signature start failed", connectionId=row["id"], error=str(error))
  return {"connection": connection, "signUrl": started["signUrl"], "signers": started["signers"]}


# ── 5. Status ────────────────────────────────────────────────────────────────────────────────────────────────


async def refresh_connection(deps: ConnectionServiceDeps) -> Row:
  """Read the connection at the provider and store what it says. Nothing to read before the application was sent. Also the sync
  cron's poll.

  What a status read stores is the provider's doing, not the reader's: it is written as the system (user_id NULL), whoever pressed
  "Uppdatera status"."""
  return await refresh_row(deps, await _require_live(deps))


async def refresh_row(deps: ConnectionServiceDeps, row: Row) -> Row:
  if not row["connection_handle"] and not row["submitted_at"]:
    return row
  system = replace(deps, actor=None)
  adapter = _require_adapter(system, row)
  snapshot = await _with_provider(system, row, lambda: adapter.connection(call_context(deps.company_id, row)))
  # A sent application the provider still does not hold after the send's deadlines is lost: hand the form back instead of showing
  # "submitted".
  lost = is_lost_application(row, snapshot, _now(system))
  if lost:
    _log.warning("collections application never reached the provider, form handed back", connectionId=row["id"], submittedAt=row["submitted_at"])
  refreshed = await _apply_snapshot(system, row, snapshot, lost_application_patch() if lost else None)
  # A status read that finds the consented terms waiting finishes that step too (the acceptance was interrupted, or onboarding
  # timed out before it).
  return await _accept_consented_terms(system, refreshed)


async def _reject_pending_batch(deps: ConnectionServiceDeps, now: datetime, reason: Literal["ladder_off", "connection_ended"]) -> None:
  """Withdraw the daily batch waiting for approval: nothing from it is sent. Turning the batch off and ending the connection both do
  this, so a batch that can no longer be approved never lingers in Att göra."""
  await update_rows(
    deps.session,
    PendingOperation,
    {"status": "rejected", "resolved_at": iso_string(now), "result_data": {"auto_rejected": True, "reason": reason}},
    _OPERATIONS.c.company_id == str(deps.company_id),
    _OPERATIONS.c.operation_type == COLLECTIONS_BATCH_TYPE,
    _OPERATIONS.c.status == "pending",
  )


# ── Ending a connection ──────────────────────────────────────────────────────────────────────────────────────


async def end_connection(deps: ConnectionServiceDeps, kind: Literal["cancel", "disconnect"]) -> Row:
  """cancel: stop an activation that is not active yet. disconnect: end a connection, allowed only with no open cases, unbooked
  collected payments or unbooked settlements (the database refuses it too). The provider is told first; on an installation that
  cannot reach it any more (no connector key for the row's route) an activation can still be cancelled locally, since nothing was
  handed over."""
  actor = _person(deps, "end_connection")
  row = await _require_live(deps)
  if kind == "cancel" and row["state"] == "active":
    raise _failure(COLLECTIONS_CONNECTION_STEP)
  if has_collection_obligations(await load_collection_obligations(deps.session, deps.company_id)):
    raise _failure(COLLECTIONS_DISCONNECT_BLOCKED)

  if row["connection_handle"] is not None or row["submitted_at"] is not None:
    adapter = _adapter_for(deps, row["route"])
    if adapter is None and kind == "disconnect":
      raise _failure(COLLECTIONS_UNAVAILABLE)
    if adapter is not None:
      act = adapter.cancel_onboarding if kind == "cancel" else adapter.disconnect
      request = {"idempotencyKey": connection_idempotency_key(row["id"], kind)}
      await _with_provider(deps, row, lambda: act(call_context(deps.company_id, row), request))
  now = _now(deps)
  ended = await _write_row(deps, row, {"state": "disconnected", "sub_status": None, "ended_by": actor.user_id, "ended_at": iso_string(now)})
  await _reject_pending_batch(deps, now, "connection_ended")
  return ended


# ── Settings ─────────────────────────────────────────────────────────────────────────────────────────────────


async def _has_unsettled_collected_payments(session: AsyncSession, company_id: str) -> bool:
  """Whether collected payments are booked on the clearing account and not yet paid out by a booked payout."""
  row = await read_row(
    session,
    "SELECT 1 AS found FROM collection_collected_payments WHERE company_id = CAST(:c AS uuid) AND status = 'booked' AND settlement_id IS NULL LIMIT 1",
    c=str(company_id),
  )
  return row is not None


async def _settings_errors(deps: ConnectionServiceDeps, row: Row, patch: Mapping[str, Any], accounts: Mapping[str, str], now: datetime) -> FieldErrors:
  errors = validate_rules_step(
    {
      "minimumAmount": patch.get("minimumAmount", row["minimum_amount"]),
      "reminderFeeTermsSince": patch.get("reminderFeeTermsSince"),
      "lateInterest": patch.get("lateInterest"),
      "ladderMode": patch.get("ladderMode", row["ladder_mode"]),
    },
    today=today_iso_stockholm(now),
    require_ladder_choice=False,
  )
  if "clearingAccount" not in patch and "payoutAccount" not in patch:
    return errors
  clearing, payout = accounts["clearing_account"], accounts["payout_account"]
  refused = validate_booking_accounts(clearing_account=clearing, payout_account=payout)
  if not refused:
    # The engine seeds a missing BAS account at booking; one it cannot resolve would refuse every booking.
    unresolvable = await find_unresolvable_accounts(deps.session, deps.company_id, [clearing, payout])
    refused = {name: "account_not_in_chart" for name, number in (("clearingAccount", clearing), ("payoutAccount", payout)) if number in unresolvable}
  # A payout credits the clearing account the connection names when it is booked, so capital booked on the old account and not paid
  # out yet would stay there while the new one went short.
  if "clearingAccount" not in refused and clearing != row["clearing_account"] and await _has_unsettled_collected_payments(deps.session, deps.company_id):
    refused["clearingAccount"] = "clearing_account_in_use"
  return {**errors, **refused}


_PLAIN_SETTINGS = {
  "autoBookCollectedPayments": "auto_book_collected_payments",
  "autoBookSettlements": "auto_book_settlements",
  "defaultStartStep": "default_start_step",
  "reminderFeeTermsSince": "reminder_fee_terms_since",
  "distributionEnabled": "distribution_enabled",
  "ladderDaysAfterDue": "ladder_days_after_due",
}
"""Settings stored as given. The booking ones stay in the ledger: the provider is not told, and the database audits every change of
them with the person (audit_collection_connections_rules)."""


async def update_connection_settings(deps: ConnectionServiceDeps, body: Any) -> Row:
  """Change the rules of a live connection; a key absent from `body` is left as it is. The provider is told only what it holds itself
  (the minimum amount and whether delivery is on), and only once onboarded. The caller gates turning delivery on (collections_flags
  'delivery_settings')."""
  actor = _person(deps, "update_connection_settings")
  patch = _plain(body, given_only=True)
  row = await _require_live(deps)
  now = _now(deps)
  accounts = {
    "clearing_account": patch.get("clearingAccount", row["clearing_account"]),
    "payout_account": patch.get("payoutAccount", row["payout_account"]),
  }
  errors = await _settings_errors(deps, row, patch, accounts, now)
  if errors:
    raise ActivationValidationError(errors)

  values: dict[str, Any] = {column: patch[key] for key, column in _PLAIN_SETTINGS.items() if key in patch}
  if "clearingAccount" in patch:
    values["clearing_account"] = accounts["clearing_account"]
  if "payoutAccount" in patch:
    values["payout_account"] = accounts["payout_account"]
  if "minimumAmount" in patch:
    values["minimum_amount"] = round_ore(patch["minimumAmount"])
  if "lateInterest" in patch:
    values |= _interest_columns(patch["lateInterest"])
  if "ladderMode" in patch and patch["ladderMode"] != row["ladder_mode"]:
    values |= _ladder_columns(patch["ladderMode"], actor, now)

  minimum_amount = values.get("minimum_amount", row["minimum_amount"])
  delivery_enabled = values.get("distribution_enabled", row["distribution_enabled"])
  provider_changed = minimum_amount != row["minimum_amount"] or delivery_enabled != row["distribution_enabled"]
  if provider_changed and row["connection_handle"]:
    adapter = _require_adapter(deps, row)
    settings = _provider_settings(minimum_amount, delivery_enabled=delivery_enabled)
    # The key names this change of this version of the row, not only the settings it lands on: Connect replays a finished key for 30
    # days, so a key made of the settings alone would answer "on, off, on" with the first "on" from its log and never tell the
    # provider. A retry after a timeout gets a new key (the failure is recorded on the row), which is harmless for a write of the
    # complete settings.
    key = connection_idempotency_key(row["id"], "settings", {**settings, "rowVersion": row["updated_at"]})
    snapshot = await _with_provider(deps, row, lambda: adapter.update_settings(call_context(deps.company_id, row), {**settings, "idempotencyKey": key}))
    current = await _apply_snapshot(deps, row, snapshot, values)
  else:
    current = await _write_row(deps, row, values)
  if values.get("ladder_mode") == "off":
    await _reject_pending_batch(deps, now, "ladder_off")
  return current
