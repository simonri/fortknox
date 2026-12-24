"""Connecting a bank with BankID through Open Payments (Connect's AIS family), and keeping that connection (port of
src/lib/bank-feed/service.ts): the service behind the session routes under /bank/open-payments, the signatory link and the
operations.

  start      the consent is created at the bank and BankID started; the attempt is a 'pending' bank_connections row
             (aggregator open_payments, provider 'open_payments', bic, the consent id in session_id, the authorisation in
             authorization_id, everything else about the attempt in consent_attempt, bank_feed_views), so poll and restart
             take no body and a person can resume from Kopplingar. A bank that signs on its own page (redirect) gets the
             entry point's return URL (bank_feed_return_url) and answers the bank's page in the challenge; the browser
             comes back with the connection named and polls as for decoupled;
  poll       fresh BankID data while pending; a valid consent's accounts are read and finalize_open_payments_consent makes
             the row await account selection (superseding older Open Payments rows for the bank and adopting the Enable
             Banking dedup scope); Svea's second consent (naming the chosen accounts) goes straight to active with the
             selection saved earlier;
  restart    a new BankID authorisation for the same consent (a new consent when the bank says the first is over);
  select     the same account selection every bank feed uses (resolve_psd2_ledger_account, save_bank_account_selection), the
             Enable Banking rows it takes over handed over (the one a switch named, and any reading only accounts this
             connection now reads: bank_feed_handover), then the first import inline; Svea gets its second consent instead,
             started as the first was (the bank's page with the entry point's return when that is how the bank signs), the
             listing consent ended once the second is valid;
  sync       "Synka nu": one read with the person present;
  disconnect the shared disconnect RPC, then the consent ended at the bank under the revocation claim of the 'openpayments'
             namespace; a consent the bank did not end stays named on the removed row, asked again by the next attempt and
             by the daily retry.

Connect counts one bank connection per company: a consent holds the place until it is ended. A new consent that replaces one
(a renewal's, Svea's listing consent) names it on the creation, so Connect keeps the old one live, outside that count, until
the new one is valid, and ends it then. A Connect deployed before it took replacements refuses over the count instead: the old
consent is ended first, as before, and the new one asked for once more without naming it (_create_consent_replacing). When
Connect refuses any other new consent over the count, start ends the removed rows' unended consents and asks once more.

The signer's personnummer comes from their BankID login or the number they typed; it is sent to the bank and never logged. The
number a consent was created with is kept encrypted (bank_connection_psus, api.auth.resource_psu) and sent on every later call
to that consent: several banks require the same PSU-ID throughout. A co-signer's own authorisation on a partly signed consent
carries the co-signer's number and never replaces the kept one.

Every function answers an OperationOutcome. `input_` carries the TS's own keys; a signer is
order_request_signer.signer_from_request's dict, with `lookupOnFile` False on the signatory link.

Accounted's statements each committed on their own. Here what a step wrote is committed before the bank is asked for the next
one (_settle): the bank keeps a consent whatever happens to the request after it, so the row that names it must stand, and no
row stays locked over a call to the bank.
"""

import asyncio
import json
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth import bank_session_revocation, bankid_signer, resource_psu
from api.bookkeeping.rows import pg_error_message, pg_row
from api.cash_accounts import configuration, supersession
from api.cash_accounts import service as cash_accounts
from api.cash_accounts.ledger_slots import normalize_iban, physical_account_key
from api.cash_accounts.manage import CashAccountRpcError
from api.common.db import current_db_context, set_session_context
from api.common.format import parse_iso_epoch_ms
from api.common.invariants.uuid import is_uuid
from api.common.logger import create_logger
from api.common.zod import compile_js_regex
from api.companies import trusted_origin
from api.companies.entity_type import is_entity_type, uses_personnummer_as_org_number
from api.events.bus import event_bus
from api.events.types import (
  BankConnectionAccountSelectionChanged,
  BankConnectionConsentGranted,
  BankConnectionRevoked,
  BankConnectionSuperseded,
  EventPayload,
  event,
)
from api.invoices.service import OperationOutcome
from api.transactions import bank_feed_connect, bank_feed_door, bank_feed_feed, bank_feed_finalize, bank_feed_party
from api.transactions.bank_aggregator import (
  AGGREGATOR_SESSION_NAMESPACE,
  LIVE_CONNECTION_STATUSES,
  OPEN_PAYMENTS_AGGREGATOR,
  OPEN_PAYMENTS_PROVIDER_SLUG,
  aggregator_of,
)
from api.transactions.bank_feed_coverage import bank_covered_by_open_payments
from api.transactions.bank_feed_errors import BANK_FEED_NOT_FOUND, BankFeedError, BankFeedRefusedError, ConsentOverError
from api.transactions.bank_feed_failure_text import consent_failure_text, refusal_names_reason
from api.transactions.bank_feed_handover import enable_banking_rows_taken_over
from api.transactions.bank_feed_party import UNATTENDED_SIGNER, psu_type_of
from api.transactions.bank_feed_return_url import BANK_CONNECT_SIGNATORY_TARGET, bank_connect_return_url
from api.transactions.bank_feed_views import (
  RETURN_REQUIRED,
  answered,
  attempt_view,
  bank_details_view,
  bank_view,
  chosen_ibans,
  connection_view,
  consent_expires_at,
  consent_party_for,
  database_failure,
  is_co_signing,
  is_quota_refusal,
  provider_failure,
  refused,
  second_consent_selection,
  to_stored_accounts,
  valid_until_requested,
)
from api.transactions.bank_return_bounce import via_canonical_origin
from api.transactions.operation_context import OperationContext
from api.transactions.trigger_sync_contract import iso_ms

STALE_ATTEMPT_MS = 60 * 60 * 1000
"""A pending attempt older than this was abandoned, unless a second signatory is still to sign."""
INITIAL_SYNC_ANSWER_MS = 20_000
"""How long the account selection waits for the first import before it answers that the import runs on (sync_pending), when
the door keeps the work alive past its answer (keepAlive: the two select routes): a two-year history with its matching passes
ran up to four minutes behind a spinner."""
INITIAL_SYNC_WAIT_MS = 240_000
"""The same wait for a door without keepAlive: it is the only thing keeping the import running, so it waits the long way."""
SVEA_BIC = "SVEASESS"
"""Svea Bank lists accounts under a first consent and reads them under a second one naming them."""

_LEDGER = compile_js_regex(r"^19\d{2}$")
_MAX_ENABLED_ACCOUNTS = 50

_ROW_COLUMNS = (
  "id, company_id, user_id, status, aggregator, provider, bic, affiliated_aspsp_id, psu_type, bank_name, session_id, authorization_id,"
  + " consent_expires, last_synced_at, initial_sync_completed_at, error_message, accounts_data, consent_attempt"
)
_RENEWED_COLUMNS = "id, status, aggregator, bic, affiliated_aspsp_id, bank_name, psu_type, session_id"
_PLACEHOLDERS = {
  "consent_expires": "CAST(CAST(:consent_expires AS text) AS timestamptz)",
  "accounts_data": "CAST(:accounts_data AS jsonb)",
  "consent_attempt": "CAST(:consent_attempt AS jsonb)",
}
_JSON_COLUMNS = ("accounts_data", "consent_attempt")

feed_log = create_logger("bank-feed/feed")
"""The feed runner's (message, meta) logger; the context's `log` is structlog's."""

_running_imports: set[asyncio.Task[dict[str, Any]]] = set()
"""The first imports under way: asyncio keeps no reference to a task of its own."""

type Row = dict[str, Any]
type RemovedConsentOutcome = Literal["ended", "already_ended", "busy", "failed"]


def _wall_ms() -> float:
  """Date.now()."""
  return float(int(time.time() * 1000))


def _now(input_: Mapping[str, Any]) -> float:
  return _wall_ms() if input_.get("now") is None else input_["now"]


async def _settle(session: AsyncSession) -> None:
  """Commit what the step wrote. Inside a caller's savepoint (the company.deleted consumer runs each disconnect in one) it
  stays with the caller's transaction."""
  if not session.in_nested_transaction():
    await session.commit()


# ── rows ────────────────────────────────────────────────────────────────────────────────────────────────────────


def _parsed(row: Any) -> Row:
  parsed = pg_row(row)
  for key in _JSON_COLUMNS:
    if isinstance(parsed.get(key), str):
      parsed[key] = json.loads(parsed[key])
  return parsed


async def _rows(ctx: OperationContext, sql: str, **params: Any) -> list[Row]:
  result = await ctx.session.execute(text(sql), {"c": str(ctx.company_id), "aggregator": OPEN_PAYMENTS_AGGREGATOR, **params})
  return [_parsed(row) for row in result.mappings()]


async def _load_row(ctx: OperationContext, connection_id: str) -> Row | None:
  if not is_uuid(connection_id):
    return None
  rows = await _rows(
    ctx,
    f"SELECT {_ROW_COLUMNS} FROM bank_connections WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND aggregator = :aggregator",
    id=connection_id,
  )
  return rows[0] if rows else None


async def _replaced_row(ctx: OperationContext, connection_id: str) -> Row | None:
  """The company's own row, of either aggregator, that an attempt names as the one it replaces."""
  rows = await _rows(
    ctx,
    f"SELECT {_RENEWED_COLUMNS} FROM bank_connections WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND aggregator IS NOT NULL",
    id=str(connection_id),
  )
  return rows[0] if rows else None


def _values(columns: Mapping[str, Any]) -> dict[str, Any]:
  return {key: json.dumps(value) if key in _JSON_COLUMNS and value is not None else value for key, value in columns.items()}


async def _write_attempt(ctx: OperationContext, row: Mapping[str, Any], patch: Mapping[str, Any]) -> None:
  assignments = ", ".join(f"{column} = {_PLACEHOLDERS.get(column, f':{column}')}" for column in patch)
  await ctx.session.execute(
    text(f"UPDATE bank_connections SET {assignments} WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND aggregator = :aggregator"),
    {"id": row["id"], "c": str(ctx.company_id), "aggregator": OPEN_PAYMENTS_AGGREGATOR, **_values(patch)},
  )
  await _settle(ctx.session)


async def _party_for(
  ctx: OperationContext, row: Mapping[str, Any], signer: Mapping[str, Any], *, require_signer: bool = False, co_signer: bool = False
) -> dict[str, Any]:
  """partyFor: the party for a call to the row's consent: the PSU-ID the consent was created with first (bank_connection_psus),
  else the typed number or the one on file. `co_signer`: a co-signer's own authorisation, carrying their number."""
  return await bank_feed_party.build_bank_feed_party(
    ctx.session,
    {
      "companyId": ctx.company_id,
      "bic": row["bic"] or "",
      "affiliatedAspspId": row["affiliated_aspsp_id"],
      "psuType": row["psu_type"],
      "signer": signer,
      "userId": ctx.user_id,
      "requireSigner": require_signer,
      "connectionId": row["id"],
      "coSigner": co_signer,
    },
  )


def _party_refused(party: Mapping[str, Any]) -> OperationOutcome:
  return refused(party["outcome"]["code"], party["outcome"].get("details"))


async def _remember_consent_psu(ctx: OperationContext, connection_id: str, party: Mapping[str, Any]) -> None:
  """Keep the number a consent for the row was just created with (a new consent overwrites)."""
  number = party["party"]["personalNumber"]
  if not number:
    return
  await resource_psu.remember_connection_psu(
    ctx.session, connection_id=connection_id, company_id=ctx.company_id, personal_number=number, source=party["source"] or "typed"
  )
  await _settle(ctx.session)


async def _emit_quietly(ctx: OperationContext, payload: EventPayload) -> None:
  emitted = event(payload)
  try:
    await event_bus.emit(emitted, session=ctx.session)
  except Exception as error:
    ctx.log.error("bank feed event not emitted", type=emitted.type, message=str(error))  # noqa: TRY400 - logged as the TS log.error did


async def _emit_superseded(ctx: OperationContext, superseded: Sequence[Mapping[str, Any]], by: str, bank_name: str | None) -> None:
  for sibling in superseded:
    await _emit_quietly(
      ctx,
      BankConnectionSuperseded(
        connection_id=str(sibling["id"]), superseded_by_id=by, bank_name=bank_name, user_id=str(ctx.user_id), company_id=str(ctx.company_id)
      ),
    )


# ── banks, overview ─────────────────────────────────────────────────────────────────────────────────────────────


def _closed(reason: str) -> OperationOutcome:
  return refused("OPEN_BANKING_NOT_AVAILABLE", {"reason": reason})


async def list_bank_feed_banks(ctx: OperationContext) -> OperationOutcome:
  """listBankFeedBanks: `{banks: [bank_view]}`; OPEN_BANKING_NOT_AVAILABLE with details `{reason}` when the door is closed for
  the company."""
  door = await bank_feed_door.open_bank_feed_door(ctx)
  if not door["ok"]:
    return _closed(door["reason"])
  try:
    banks = await door["connect"].banks(str(ctx.company_id))
  except Exception as error:
    return provider_failure(error, ctx.log)
  pilot = bank_feed_door.reaches_uncovered_banks(str(ctx.company_id))
  return answered({"banks": [bank_view(bank, pilot or bank_covered_by_open_payments(bank["name"])) for bank in banks]})


async def get_bank_feed_bank_details(ctx: OperationContext, bic: str) -> OperationOutcome:
  """getBankFeedBankDetails: one bank by its upper-case BIC."""
  door = await bank_feed_door.open_bank_feed_door(ctx)
  if not door["ok"]:
    return _closed(door["reason"])
  bank = await _bank_details(ctx, door["connect"], bic)
  return bank if isinstance(bank, OperationOutcome) else answered(bank_details_view(bank))


async def _bank_details(ctx: OperationContext, connect: Any, bic: str) -> Mapping[str, Any] | OperationOutcome:
  try:
    return await connect.get_bank_details(str(ctx.company_id), bic)
  except Exception as error:
    if isinstance(error, BankFeedRefusedError) and error.code == BANK_FEED_NOT_FOUND:
      return refused("BANK_CONSENT_UNKNOWN_BANK")
    return provider_failure(error, ctx.log)


async def get_bank_feed_overview(ctx: OperationContext) -> OperationOutcome:
  """getBankFeedOverview: the company's Open Payments connections and whether it may make one. `signer_known`: the person has a
  personnummer on file (BankID login or remembered), so no typing is needed; never the number itself."""
  door = await bank_feed_door.open_bank_feed_door(ctx)
  rows = await _rows(
    ctx,
    f"""SELECT {_ROW_COLUMNS} FROM bank_connections WHERE company_id = CAST(:c AS uuid) AND aggregator = :aggregator
          AND status IN ('pending', 'pending_selection', 'active', 'error', 'expired') ORDER BY created_at DESC""",
  )
  return answered(
    {
      "available": door["ok"],
      "reason": None if door["ok"] else door["reason"],
      "connections": [connection_view(row) for row in rows],
      "signer_known": await bankid_signer.has_signer_on_file(ctx.session, ctx.user_id),
    }
  )


async def get_bank_feed_connection(ctx: OperationContext, connection_id: str) -> OperationOutcome:
  """getBankFeedConnection: one connection as the dashboard shows it; NOT_FOUND for a row the company does not have (an id that
  is no uuid included: the session routes pass the path value through)."""
  row = await _load_row(ctx, connection_id)
  return answered(connection_view(row)) if row else refused("NOT_FOUND")


# ── start, poll, restart ────────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _SigningReturn:
  """Where a redirect signing sends the browser back: the entry point, on the resolved app origin; the signatory page carries
  its link token."""

  surface: str
  origin: str
  token: str | None


def _signing_return(surface: str | None, input_: Mapping[str, Any]) -> _SigningReturn | None:
  origin, token = input_.get("returnOrigin"), input_.get("returnToken")
  if not surface or not origin:
    return None
  # The signatory page is reachable only through its link: without the token there is no page to come back to.
  if surface == BANK_CONNECT_SIGNATORY_TARGET and not token:
    return None
  return _SigningReturn(surface, origin, token)


async def _start_signing(
  ctx: OperationContext, connect: Any, row: Row, party: Mapping[str, Any], method: str, ret: _SigningReturn | None, *, co_signing: bool = False
) -> OperationOutcome:
  if method == "redirect" and ret is None:
    return RETURN_REQUIRED
  asked: dict[str, Any] = {"party": party, "consentId": row["session_id"], "method": method}
  if method == "redirect" and ret is not None:
    # Connect takes returns on the canonical origin only: a brand host's return goes through the hop there
    # (bank_return_bounce).
    page = bank_connect_return_url(ret.origin, ret.surface, row["id"], token=ret.token)
    asked |= {"returnUrl": via_canonical_origin(page, trusted_origin.get_canonical_app_origin()), "returnState": row["id"]}
  try:
    started = await connect.start_consent_signing(str(ctx.company_id), asked)
  except Exception as error:
    return provider_failure(error, ctx.log)
  attempt = {**(row["consent_attempt"] or {}), **({"co_signing": True} if co_signing else {})}
  authorisation_id = started["providerAuthorisationId"]
  # The bank imposed its own page on a start made for our screen: without a return URL there is no way back, so the attempt is
  # over.
  if started["method"] == "redirect" and method != "redirect":
    attempt |= {
      "method": method,
      "state": "failed",
      "sca_status": started.get("scaStatus"),
      "failure_code": "SCA_REDIRECT_UNSUPPORTED",
      "started_at": iso_ms(_wall_ms()),
    }
    await _write_attempt(ctx, row, {"authorization_id": authorisation_id, "consent_attempt": attempt})
    return refused("BANK_CONSENT_REDIRECT_UNSUPPORTED")
  # The other way round, a bank that signs in our screen anyway answers a redirect start with a decoupled challenge: the attempt
  # goes on with the bank's method, and the browser shows the QR or the same-device button.
  effective = started["method"] if method == "redirect" else method
  view = attempt_view(effective, authorisation_id, started)
  attempt |= {
    "method": effective,
    "state": view["state"],
    "sca_status": started.get("scaStatus"),
    "failure_code": view["failure_code"],
    "started_at": iso_ms(_wall_ms()),
    **({"return_to": ret.surface} if ret else {}),
  }
  await _write_attempt(ctx, row, {"authorization_id": authorisation_id, "consent_attempt": attempt})
  return answered({"connection_id": row["id"], "attempt": view})


@dataclass(frozen=True, slots=True)
class _ReplacedConsent:
  """The consent a new one replaces: a renewal's, or Svea's listing consent that its second consent (naming the chosen
  accounts) replaces. `connection_id`: the row that keeps the PSU-ID the replaced consent was created with. `release` ends the
  replaced consent to free the company's one place, for a Connect deployed before it took replacements (it strips the field and
  refuses over the count); True when asking again can succeed."""

  consent_id: str
  connection_id: str
  release: Callable[[], Awaitable[bool]]


async def _create_consent_replacing(ctx: OperationContext, connect: Any, input_: Mapping[str, Any], replaced: _ReplacedConsent | None) -> dict[str, Any]:
  """createConsentReplacing: creates a consent, naming the one it replaces. A Connect that takes replacements keeps the old
  consent live, outside the company's one place, until the new one is valid, then ends it with the PSU-ID it was created with (a
  renewal by another signatory must not end it under the new signer's number). A Connect that does not refuses over the count:
  the old consent is ended first, as before replacements, and the new one asked for once more without naming it, since it is
  gone. Works against either."""
  company_id = str(ctx.company_id)
  if replaced is None:
    return await connect.create_consent(company_id, input_)
  kept = await resource_psu.stored_connection_psu(ctx.session, replaced.connection_id)
  try:
    return await connect.create_consent(
      company_id,
      {**input_, "replacesConsentId": replaced.consent_id, **({"replacedPersonalNumber": kept.personal_number} if kept else {})},
    )
  except Exception as error:
    if not is_quota_refusal(error) or not await replaced.release():
      raise
    return await connect.create_consent(company_id, input_)


def _listing_consent(ctx: OperationContext, connect: Any, connection_id: str, party: Mapping[str, Any], consent_id: str) -> _ReplacedConsent:
  """Svea's listing consent, replaced by its second consent."""

  async def end_listing_consent() -> bool:
    # The place is free afterwards even when the bank refuses the end (Connect releases its row whatever the bank answers, and
    # one already ended answers so), so asking again may follow.
    try:
      await connect.revoke_consent(str(ctx.company_id), {"party": party, "consentId": consent_id})
    except Exception as error:
      ctx.log.warning("svea listing consent not ended before the second consent", connectionId=connection_id, error=str(error))
    return True

  return _ReplacedConsent(consent_id, connection_id, end_listing_consent)


def _renewed_consent(ctx: OperationContext, connect: Any, renewed: Row) -> _ReplacedConsent:
  """The consent a renewal replaces. Should Connect refuse over the company's one place anyway, the release frees what the
  company no longer needs (that consent, and the removed rows' unended ones)."""
  return _ReplacedConsent(renewed["session_id"], renewed["id"], lambda: _release_held_consents(ctx, connect, renewed))


async def _replaced_consent_of(ctx: OperationContext, connect: Any, row: Row, party: Mapping[str, Any]) -> _ReplacedConsent | None:
  """replacedConsentOf: the consent a pending row's new consent replaces, for a restart that has to create the consent anew:
  Svea's listing consent on the row itself, or the consent of the row the attempt renews while that row still holds one."""
  attempt = row["consent_attempt"] or {}
  listing = attempt.get("listing_consent_id")
  if attempt.get("listing_only") is not True and listing and listing != row["session_id"]:
    return _listing_consent(ctx, connect, row["id"], party, listing)
  if not attempt.get("renews_connection_id"):
    return None
  renewed = await _replaced_row(ctx, attempt["renews_connection_id"])
  if renewed is None or not renewed["session_id"] or renewed["status"] == "revoked":
    return None
  return _renewed_consent(ctx, connect, renewed)


async def _revoke_quietly(ctx: OperationContext, connect: Any, party: Mapping[str, Any], consent_id: str) -> None:
  """connect.revokeConsent(...).catch(() => {})."""
  try:
    await connect.revoke_consent(str(ctx.company_id), {"party": party, "consentId": consent_id})
  except Exception:
    return


async def _sweep_abandoned_attempts(ctx: OperationContext, connect: Any, party: Mapping[str, Any], bic: str, now: float) -> None:
  """A new attempt replaces an abandoned one for the same bank, and the company's stale attempts go with it. A partially
  authorised attempt waits for its second signatory and is never swept. Never-finished rows hold no data."""
  try:
    async with ctx.session.begin_nested():
      pending = await _rows(
        ctx,
        """SELECT id, bic, created_at, session_id, consent_attempt FROM bank_connections
            WHERE company_id = CAST(:c AS uuid) AND aggregator = :aggregator AND status = 'pending'""",
      )
  except DBAPIError:
    return

  def abandoned(row: Row) -> bool:
    attempt = row["consent_attempt"] or {}
    if attempt.get("state") == "partially_authorised":
      return False
    started_at = parse_iso_epoch_ms(attempt.get("started_at") or row["created_at"])
    return row["bic"] == bic or (started_at is not None and started_at < now - STALE_ATTEMPT_MS)

  swept = [row for row in pending if abandoned(row)]
  if not swept:
    return
  # End each abandoned attempt's consent before its row goes: a company holds one bank connection at Connect, and a consent
  # left behind would hold that place and refuse this new attempt. Best effort: one already ended (or never signed) answers so,
  # which changes nothing here.
  await asyncio.gather(*(_revoke_quietly(ctx, connect, party, row["session_id"]) for row in swept if row["session_id"]))
  try:
    async with ctx.session.begin_nested():
      await ctx.session.execute(
        text("""DELETE FROM bank_connections WHERE id = ANY(CAST(:ids AS uuid[])) AND company_id = CAST(:c AS uuid)
                 AND aggregator = :aggregator AND status = 'pending'"""),
        {"ids": [row["id"] for row in swept], "c": str(ctx.company_id), "aggregator": OPEN_PAYMENTS_AGGREGATOR},
      )
  except DBAPIError as error:
    ctx.log.warning("abandoned bank consent attempts not removed", message=pg_error_message(error))
  await _settle(ctx.session)


async def _entity_type(ctx: OperationContext) -> str | None:
  try:
    async with ctx.session.begin_nested():
      return (await ctx.session.execute(text("SELECT entity_type FROM companies WHERE id = CAST(:c AS uuid)"), {"c": str(ctx.company_id)})).scalar_one_or_none()
  except DBAPIError:
    return None


async def _insert_attempt(ctx: OperationContext, columns: Mapping[str, Any]) -> Row:
  names = ", ".join(columns)
  placeholders = ", ".join(_PLACEHOLDERS.get(column, f":{column}") for column in columns)
  async with ctx.session.begin_nested():
    row = (
      (await ctx.session.execute(text(f"INSERT INTO bank_connections ({names}) VALUES ({placeholders}) RETURNING {_ROW_COLUMNS}"), _values(columns)))
      .mappings()
      .one()
    )
  await _settle(ctx.session)
  return _parsed(row)


async def start_bank_feed_consent(ctx: OperationContext, input_: Mapping[str, Any]) -> OperationOutcome:
  """startBankFeedConsent. `input_`: {bic, affiliatedAspspId?, accountContext?, method, signer, replaceConnectionId?,
  returnTo?, returnOrigin?, returnToken?, now?}. `replaceConnectionId`: the connection this one replaces, an Enable Banking row
  (switch, handed over at account selection) or an Open Payments row (renewal, superseded when the new consent is valid).
  `returnTo` / `returnOrigin`: redirect, the entry point to come back to and the app origin the request came to; `returnToken`:
  the signatory page's link token (the koppla target only)."""
  door = await bank_feed_door.open_bank_feed_door(ctx)
  if not door["ok"]:
    return _closed(door["reason"])
  connect = door["connect"]
  now = _now(input_)

  # The connection this one replaces. An Open Payments row is a RENEWAL: its bank, sparbank, name and agreement context fix the
  # new consent, and finalize_open_payments_consent supersedes it as it does any older row of the bank once the new consent is
  # valid (the new recurring consent makes the old one expire at the bank when authorised). An Enable Banking row is a SWITCH,
  # handed over at account selection.
  replace_id = str(input_["replaceConnectionId"]) if input_.get("replaceConnectionId") else None
  renewed: Row | None = None
  if replace_id:
    old = await _replaced_row(ctx, replace_id)
    if old is None or old["status"] == "revoked":
      return refused("NOT_FOUND", {"field": "replace_connection_id"})
    if aggregator_of(old) == OPEN_PAYMENTS_AGGREGATOR:
      renewed = old
  # A renewal stays at its bank: the row's BIC, not the browser's, and a browser naming another bank is a bug surfaced, not a
  # silent move.
  if renewed and renewed["bic"] and input_["bic"] != renewed["bic"]:
    return refused("VALIDATION_ERROR", {"field": "bic", "reason": "renewal_other_bank"})
  bank = await _bank_details(ctx, connect, renewed["bic"] if renewed and renewed["bic"] else input_["bic"])
  if isinstance(bank, OperationOutcome):
    return bank

  # The sparbank behind a shared BIC: the connection is named after it, not after Swedbank, so the rows and the title say which
  # bank it is. A renewal keeps the row's sparbank.
  affiliated_id = input_.get("affiliatedAspspId")
  if renewed and renewed["affiliated_aspsp_id"] is not None:
    affiliated_id = renewed["affiliated_aspsp_id"]
  affiliate = next((a for a in bank["affiliates"] if a["id"] == affiliated_id), None) if affiliated_id else None
  if affiliated_id and bank["affiliates"] and affiliate is None:
    return refused("VALIDATION_ERROR", {"field": "affiliated_aspsp_id", "reason": "unknown_affiliate"})
  # A bank that only signs on its own page is started that way when the caller said where to come back to; a bank that also
  # signs in our screen keeps the method the person chose. Decided before anything is created, so a redirect without a return
  # leaves no consent behind.
  ret = _signing_return(input_.get("returnTo"), input_)
  method = "redirect" if bank.get("decoupled") is False and bank.get("redirect") is True and ret else input_["method"]
  if method == "redirect" and ret is None:
    return RETURN_REQUIRED

  # The bank agreement of a legal form that trades under the owner's personnummer is the owner's private one; every other form
  # has a corporate agreement. The caller may say otherwise; a renewal keeps the agreement the consent was granted under.
  if renewed and renewed["psu_type"] in ("personal", "business"):
    psu_type = renewed["psu_type"]
  else:
    entity_type = await _entity_type(ctx)
    private = is_entity_type(entity_type) and uses_personnummer_as_org_number(entity_type)
    psu_type = psu_type_of(input_.get("accountContext") or ("private" if private else "corporate"))
  party = await bank_feed_party.build_bank_feed_party(
    ctx.session,
    {
      "companyId": ctx.company_id,
      "bic": bank["bic"],
      "affiliatedAspspId": affiliated_id,
      "psuType": psu_type,
      "signer": input_["signer"],
      "userId": ctx.user_id,
      "requireSigner": True,
    },
  )
  if not party["ok"]:
    return _party_refused(party)
  await _sweep_abandoned_attempts(ctx, connect, party["party"], bank["bic"], now)

  # A renewal names the consent it replaces.
  replaced = _renewed_consent(ctx, connect, renewed) if renewed and renewed["session_id"] else None
  created = await _create_first_consent(ctx, connect, {"party": consent_party_for(party["party"], method), "validUntil": valid_until_requested(now)}, replaced)
  if isinstance(created, OperationOutcome):
    return created

  extended = bank.get("extendedTransactionHistoryMaxDays")
  attempt = {
    "method": method,
    "state": "pending",
    "started_at": iso_ms(now),
    "listing_only": bank["bic"] == SVEA_BIC,
    # The Enable Banking row a switch hands over at selection; a renewed Open Payments row is superseded by finalize instead,
    # never handed over.
    "replace_connection_id": None if renewed else replace_id,
    "extended_history_days": extended if extended is not None else bank.get("transactionHistoryMaxDays"),
    "return_to": ret.surface if ret else None,
    **({"renews_connection_id": replaced.connection_id} if replaced else {}),
  }
  try:
    row = await _insert_attempt(
      ctx,
      {
        "company_id": str(ctx.company_id),
        "user_id": str(ctx.user_id),
        "aggregator": OPEN_PAYMENTS_AGGREGATOR,
        "provider": OPEN_PAYMENTS_PROVIDER_SLUG,
        # The same name as the renewed row: finalize supersedes by bank_name.
        "bank_name": renewed["bank_name"] if renewed and renewed["bank_name"] is not None else affiliate["name"] if affiliate else bank["name"],
        "bic": bank["bic"],
        "affiliated_aspsp_id": affiliated_id,
        "session_id": created["consentId"],
        "status": "pending",
        "psu_type": psu_type,
        "consent_expires": consent_expires_at(created["validUntil"]),
        "consent_attempt": attempt,
      },
    )
  except DBAPIError as error:
    # Nothing points at the consent: end it rather than leave it signable.
    await _revoke_quietly(ctx, connect, party["party"], created["consentId"])
    return refused("INTERNAL_ERROR", error=error)
  # The bank accepted the consent with this PSU-ID: every later call to it sends the same one.
  await _remember_consent_psu(ctx, row["id"], party)
  return await _start_signing(ctx, connect, row, party["party"], method, ret)


async def _create_first_consent(
  ctx: OperationContext, connect: Any, input_: Mapping[str, Any], replaced: _ReplacedConsent | None
) -> dict[str, Any] | OperationOutcome:
  try:
    return await _create_consent_replacing(ctx, connect, input_, replaced)
  except Exception as error:
    failure: Exception = error
  # Connect holds one bank connection per company. A place held by a removed connection's consent that the bank did not end at
  # the time is freed, and the consent asked for once more. (A renewal's release has already done so.)
  if replaced is None and is_quota_refusal(failure) and await _release_held_consents(ctx, connect, None):
    try:
      return await connect.create_consent(str(ctx.company_id), input_)
    except Exception as error:
      failure = error
  ctx.log.warning("bank consent did not start", code=failure.code if isinstance(failure, BankFeedError) else None)
  return provider_failure(failure, ctx.log)


def _refused_without_reason(outcome: OperationOutcome) -> bool:
  """refusedWithoutReason: a restart the bank refused without a reason the person can act on: the provider gave no code we have
  a sentence for, or only its catch-all (refusal_names_reason). What the banks answered there in production was about the
  consent, never the person: "Cannot create consent authorisation when consentStatus is Rejected" (FORMAT_ERROR), "A consent
  authorisation already exist for consent ..." (UNEXPECTED_ERROR). Asking again for the same consent never answers otherwise."""
  return outcome.code == "BANK_PROVIDER_REFUSED" and not refusal_names_reason(outcome.details.get("provider_code"))


async def restart_bank_feed_consent(ctx: OperationContext, input_: Mapping[str, Any]) -> OperationOutcome:
  """restartBankFeedConsent. `input_`: {connectionId, method?, signer?, returnTo?, returnOrigin?, returnToken?, now?}.
  `returnTo`: redirect, the entry point to come back to (the row's own when absent)."""
  connect = bank_feed_connect.get_bank_feed_connect()
  if connect is None:
    return _closed("no_connector")
  row = await _load_row(ctx, input_["connectionId"])
  if row is None:
    return refused("NOT_FOUND")
  if row["status"] != "pending" or not row["session_id"] or not row["bic"]:
    return refused("BANK_CONSENT_CHANGED")
  attempt = row["consent_attempt"] or {}
  ret = _signing_return(input_.get("returnTo") or attempt.get("return_to"), input_)
  # The bank imposed its own page on the last attempt (SCA_REDIRECT_UNSUPPORTED): "starta om och välj bankens sida" is this
  # restart, so it goes there when the browser said where to come back to, whatever method it asked for.
  imposed = attempt.get("state") == "failed" and attempt.get("failure_code") == "SCA_REDIRECT_UNSUPPORTED"
  # A partly signed consent waits for a co-signer: their own BankID, their number. Any other restart is the same consent again,
  # with the PSU-ID it was created with.
  co_signing = is_co_signing(row["consent_attempt"])
  # The partly signed consent keeps the way it was created to be signed (consent_party_for): one first signed on the bank's page
  # is co-signed there, when the browser said where to come back to, whatever method it asked for. The co-signer's screen offers
  # BankID here at a bank that signs both ways, which that consent would refuse.
  at_bank = imposed or (co_signing and attempt.get("method") == "redirect")
  method = "redirect" if at_bank and ret else input_.get("method") or attempt.get("method") or "qr"
  party = await _party_for(ctx, row, input_.get("signer") or UNATTENDED_SIGNER, co_signer=co_signing)
  if not party["ok"]:
    return _party_refused(party)
  # A consent the bank will not sign again is created anew: one whose signing window closed (over), and one the bank refuses to
  # start a signing on without a reason for the person (_refused_without_reason: rejected at the bank, already holding its one
  # authorisation, created for another way to sign). The attempt record (listing-only, the row a switch replaces, the return)
  # carries over, and the new consent names the live one it replaces as the first did (a renewal's, Svea's listing consent):
  # without it, that consent holds the company's one place at Connect and the new one is refused. A co-signer signs the partly
  # signed consent or none: their refusal stands.
  started = await _start_signing(ctx, connect, row, party["party"], method, ret, co_signing=co_signing)
  if started.ok:
    return started
  without_reason = not co_signing and _refused_without_reason(started)
  if started.code != "BANK_CONSENT_OVER" and not without_reason:
    return started
  # The refused consent is not over at the bank and holds the company's place at Connect (an unsigned one for a quarter of an
  # hour), so it is ended first.
  if without_reason and not await _end_refused_consent(ctx, connect, row, party["party"]):
    return started
  try:
    replaced = await _replaced_consent_of(ctx, connect, row, party["party"])
  except DBAPIError as error:
    return provider_failure(error, ctx.log)
  asked: dict[str, Any] = {"party": consent_party_for(party["party"], method), "validUntil": valid_until_requested(_now(input_))}
  if (attempt.get("selection") or {}).get("accounts") is not None:
    asked["accounts"] = chosen_ibans(row)
  try:
    created = await _create_consent_replacing(ctx, connect, asked, replaced)
  except Exception as error:
    return provider_failure(error, ctx.log)
  # A new consent, created with this party's PSU-ID and signed from the start: it replaces the kept number, and nobody co-signs
  # it yet.
  anew = {**attempt, "co_signing": False}
  await _write_attempt(
    ctx,
    row,
    {
      "session_id": created["consentId"],
      "consent_expires": consent_expires_at(created["validUntil"]),
      "authorization_id": None,
      "consent_attempt": anew,
    },
  )
  await _remember_consent_psu(ctx, row["id"], party)
  return await _start_signing(ctx, connect, {**row, "session_id": created["consentId"], "consent_attempt": anew}, party["party"], method, ret)


async def _end_refused_consent(ctx: OperationContext, connect: Any, row: Row, party: Mapping[str, Any]) -> bool:
  """Whether the refused consent's place at Connect is free. Connect frees it whatever the bank answers; when Connect itself did
  not answer the place may still be held, and a new consent refused over it would end the live consent a renewal replaces
  (_create_consent_replacing's release): then the refusal stands instead."""
  try:
    await connect.revoke_consent(str(ctx.company_id), {"party": party, "consentId": row["session_id"]})
  except Exception as error:
    ctx.log.warning("refused bank consent not ended before its replacement", connectionId=row["id"], message=str(error))
    return isinstance(error, BankFeedError) and not error.retryable
  return True


async def _account_choices(ctx: OperationContext, accounts: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  """accountChoices: the accounts of a connection awaiting selection, each with the ledger it would get and the one it already
  has.

  - preselected: the company's accounts (ORGA) start selected; the signer's own (PRIV) do not.
  - suggested_ledger_account: the BAS number a new account would get.
  - matches_existing: the ledger of the cash account this company already books the same IBAN + currency on; None when none.
  - ledger_kept: suggested_ledger_account is the number the stored account already carries (a poll repeated after a selection was
    saved), not one handed out now. The selection screen moves a fresh suggestion to follow what the person ticks, never a kept
    one."""
  used: set[str] = set()
  views: dict[str, dict[str, Any]] = {}
  # Selected accounts are placed first so they get the natural BAS numbers.
  ordered = sorted(accounts, key=lambda a: a.get("enabled") is False)
  # The seeded row goes to the account its onboarding payment details name (crm#1498).
  consent = [a for a in ordered if a.get("enabled") is not False and not a.get("ledger_account")]
  for account in ordered:
    suggested = account.get("ledger_account")
    kept = suggested is not None
    existing: str | None = None
    if not suggested:
      try:
        async with ctx.session.begin_nested():
          resolved = await _resolve_ledger(ctx, account, consent, used)
      except Exception:
        resolved = None
      suggested = resolved["ledgerAccount"] if resolved else None
      if resolved and resolved["source"] == "iban":
        existing = resolved["ledgerAccount"]
    if suggested:
      used.add(suggested)
    enabled = account.get("enabled") is not False
    views[account["uid"]] = {
      "uid": account["uid"],
      "name": account.get("name"),
      "iban": account.get("iban"),
      "bban": account.get("bban"),
      "currency": account["currency"],
      "usage": account.get("usage"),
      "preselected": enabled,
      "enabled": enabled,
      "suggested_ledger_account": suggested,
      "matches_existing": existing,
      "ledger_kept": kept,
    }
  return [views[a["uid"]] for a in accounts]


async def _resolve_ledger(ctx: OperationContext, account: Mapping[str, Any], consent: Sequence[Mapping[str, Any]], used: set[str]) -> dict[str, Any] | None:
  return await cash_accounts.resolve_psd2_ledger_account(
    ctx.session,
    ctx.company_id,
    ctx.user_id,
    {
      "iban": account.get("iban"),
      "bban": account.get("bban"),
      "currency": account["currency"],
      "accountName": account.get("name"),
      "consent": consent,
      "exclude": used,
      "prepareOnly": True,
    },
  )


async def poll_bank_feed_consent(ctx: OperationContext, input_: Mapping[str, Any]) -> OperationOutcome:
  """pollBankFeedConsent. `input_`: {connectionId, signer?}. `accounts` is answered on valid while the connection awaits
  account selection; `needs_second_consent` for Svea, whose first consent only lists accounts; `status` is the connection's
  after this poll."""
  connect = bank_feed_connect.get_bank_feed_connect()
  if connect is None:
    return _closed("no_connector")
  row = await _load_row(ctx, input_["connectionId"])
  if row is None:
    return refused("NOT_FOUND")
  attempt = row["consent_attempt"] or {}
  method = attempt.get("method") or "qr"

  def base(state: str, **extra: Any) -> OperationOutcome:
    view = {
      "connection_id": row["id"],
      "state": state,
      "method": method,
      "challenge": None,
      "sca_status": None,
      "step": None,
      "failure_code": None,
      "failure_text": None,
      "status": row["status"],
    }
    return answered({**view, **extra})

  # A second poll that also saw the consent valid finds the work done.
  if row["status"] == "pending_selection":
    return base(
      "valid",
      accounts=await _account_choices(ctx, row["accounts_data"] or []),
      consent_expires=row["consent_expires"],
      needs_second_consent=(attempt.get("selection") or {}).get("listing_only") is True,
    )
  if row["status"] == "active":
    return base("valid", consent_expires=row["consent_expires"])
  if row["status"] != "pending" or not row["session_id"] or not row["bic"]:
    return refused("BANK_CONSENT_CHANGED")
  if not row["authorization_id"]:
    failure = attempt.get("failure_code") or "SIGNING_UNSUCCESSFUL"
    return base("failed", failure_code=failure, failure_text=consent_failure_text(failure).sv)

  # The consent's own calls carry the PSU-ID it was created with; a co-signer's authorisation is polled with the co-signer's
  # number.
  signer = input_.get("signer") or UNATTENDED_SIGNER
  party = await _party_for(ctx, row, signer)
  if not party["ok"]:
    return _party_refused(party)
  signing_party = party["party"]
  if is_co_signing(row["consent_attempt"]):
    co_signer = await _party_for(ctx, row, signer, co_signer=True)
    if not co_signer["ok"]:
      return _party_refused(co_signer)
    signing_party = co_signer["party"]
  try:
    progress = await connect.poll_consent_signing(
      str(ctx.company_id),
      {"party": signing_party, "consentId": row["session_id"], "providerAuthorisationId": row["authorization_id"], "method": method},
    )
  except Exception as error:
    return provider_failure(error, ctx.log)

  state, sca_status = progress["state"], progress.get("scaStatus")
  if state in ("pending", "partially_authorised"):
    if attempt.get("state") != state or attempt.get("sca_status") != sca_status:
      await _write_attempt(ctx, row, {"consent_attempt": {**attempt, "state": state, "sca_status": sca_status}})
    view = attempt_view(method, row["authorization_id"], progress)
    return base(state, challenge=view["challenge"], sca_status=view["sca_status"], step=view["step"])
  if state == "failed":
    # The attempt is over but the row stays: restart gives it a new authorisation.
    failure = progress.get("failureCode") or "SIGNING_UNSUCCESSFUL"
    await _write_attempt(ctx, row, {"consent_attempt": {**attempt, "state": "failed", "sca_status": sca_status, "failure_code": failure}})
    return base("failed", sca_status=sca_status, failure_code=failure, failure_text=consent_failure_text(failure).sv)
  return await _consent_valid(ctx, connect, row, party["party"], progress, base)


async def _consent_valid(
  ctx: OperationContext, connect: Any, row: Row, party: Mapping[str, Any], progress: Mapping[str, Any], base: Callable[..., OperationOutcome]
) -> OperationOutcome:
  """Valid: read the accounts and make the row await selection, once."""
  attempt = row["consent_attempt"] or {}
  listing_only = attempt.get("listing_only") is True
  try:
    accounts = await connect.accounts(str(ctx.company_id), {"party": party, "consentId": row["session_id"], "withBalance": not listing_only})
  except Exception as error:
    return provider_failure(error, ctx.log)
  expires = consent_expires_at(progress["validUntil"]) if progress.get("validUntil") else row["consent_expires"]
  try:
    async with ctx.session.begin_nested():
      receipt = await bank_feed_finalize.finalize_open_payments_consent(
        ctx.session, ctx.company_id, ctx.user_id, row["id"], row["session_id"], expires, to_stored_accounts(accounts, iso_ms(_wall_ms()))
      )
  except (CashAccountRpcError, DBAPIError) as error:
    return database_failure(error)
  await _settle(ctx.session)
  if receipt["already_finalized"] is not True:
    await _emit_quietly(
      ctx,
      BankConnectionConsentGranted(
        connection_id=row["id"],
        bank_name=row["bank_name"],
        account_count=len(receipt["accounts"]),
        consent_expires_at=expires,
        user_id=str(ctx.user_id),
        company_id=str(ctx.company_id),
      ),
    )
    await _emit_superseded(ctx, receipt["superseded"], row["id"], row["bank_name"])

  # Svea's second consent: the person chose the accounts before signing it, so the selection is saved now and the connection
  # goes straight to active. The first import is the sync the browser asks for next. The listing consent has served its purpose
  # only now that the second one is valid: ending it is best effort.
  chosen = (attempt.get("selection") or {}).get("accounts")
  if chosen is None or listing_only:
    return base(
      "valid",
      accounts=await _account_choices(ctx, receipt["accounts"]),
      consent_expires=expires,
      needs_second_consent=listing_only,
      status="pending_selection",
    )
  fresh = await _load_row(ctx, row["id"])
  if fresh is not None:
    selection = second_consent_selection(chosen, row["accounts_data"] or [], fresh["accounts_data"] or [])
    # A chosen account the second consent does not cover: the person chooses again from the accounts it does. The listing
    # consent stays, as for any selection that is not saved.
    if selection is None:
      return base(
        "valid",
        accounts=await _account_choices(ctx, fresh["accounts_data"] or []),
        consent_expires=expires,
        needs_second_consent=False,
        status="pending_selection",
      )
    saved = await _save_selection(ctx, fresh, selection, {}, skip_initial_sync=True)
    if not saved.ok:
      return saved
  listing_consent_id = attempt.get("listing_consent_id")
  if listing_consent_id and listing_consent_id != row["session_id"]:
    await _settle(ctx.session)
    await _revoke_quietly(ctx, connect, party, listing_consent_id)
  return base("valid", consent_expires=expires, status="active")


# ── select, sync, disconnect ────────────────────────────────────────────────────────────────────────────────────


def _selection_refusal(existing: Sequence[Mapping[str, Any]], selection: Sequence[Mapping[str, Any]]) -> OperationOutcome | None:
  known = {a["uid"] for a in existing}
  if any(a["uid"] not in known for a in selection):
    return refused("VALIDATION_ERROR", {"field": "accounts", "reason": "unknown_account"})
  if any(a.get("ledgerAccount") and not _LEDGER.search(a["ledgerAccount"]) for a in selection):
    return refused("VALIDATION_ERROR", {"field": "ledger_account", "reason": "not_a_bank_account"})
  return None


async def _planned_selection(
  ctx: OperationContext, existing: Sequence[Mapping[str, Any]], enabled: Sequence[Mapping[str, Any]], asked: Mapping[str, Mapping[str, Any]]
) -> list[dict[str, Any]] | OperationOutcome:
  """The accounts as save_bank_account_selection takes them, each selected one with its ledger and the cash row it keeps."""
  explicit = [ledger for a in enabled if (ledger := asked[a["uid"]].get("ledgerAccount"))]
  if len(set(explicit)) != len(explicit):
    return refused("BANK_SELECTION_LEDGER_CONFLICT")
  # The company's cash rows: an account already synced before (by another feed or connection) keeps its row and history when its
  # IBAN matches.
  try:
    async with ctx.session.begin_nested():
      cash_rows = await _rows(ctx, "SELECT id, iban, currency, ledger_account FROM cash_accounts WHERE company_id = CAST(:c AS uuid)")
  except DBAPIError as error:
    return database_failure(error)

  # Selected accounts claim their BAS numbers first. An unselected account keeps the number it already had only while no selected
  # account wants it (it yields, as in every bank feed's picker), and never gets a new one.
  used = set(explicit)
  selected: dict[str, dict[str, Any]] = {}
  # The seeded row goes to the account its onboarding payment details name (crm#1498).
  consent = [a for a in enabled if not asked[a["uid"]].get("ledgerAccount") and not a.get("ledger_account")]
  for account in enabled:
    ledger = asked[account["uid"]].get("ledgerAccount") or account.get("ledger_account")
    reuse: str | None = None
    if not ledger or (ledger in used and ledger not in explicit):
      resolved = await _resolve_ledger(ctx, account, consent, used)
      if not resolved:
        return refused("BANK_SELECTION_LEDGER_CONFLICT")
      ledger, reuse = resolved["ledgerAccount"], resolved["reuseCashAccountId"]
    used.add(ledger)
    physical = physical_account_key(account)
    if not reuse and physical:
      reuse = next((r["id"] for r in cash_rows if physical_account_key(r) == physical and r["ledger_account"] == ledger), None)
    selected[account["uid"]] = {
      "uid": account["uid"],
      "enabled": True,
      "currency": account["currency"],
      "ledger_account": ledger,
      "reuse_cash_account_id": str(reuse) if reuse else None,
    }
  selections: list[dict[str, Any]] = []
  for account in existing:
    if account["uid"] in selected:
      selections.append(selected[account["uid"]])
      continue
    kept = account.get("ledger_account")
    selections.append(
      {
        "uid": account["uid"],
        "enabled": False,
        "currency": account["currency"],
        **({"ledger_account": kept} if kept and kept not in used else {}),
        "reuse_cash_account_id": None,
      }
    )
  return selections


async def _save_selection(
  ctx: OperationContext, row: Row, selection: Sequence[Mapping[str, Any]], input_: Mapping[str, Any], *, skip_initial_sync: bool = False
) -> OperationOutcome:
  """saveSelection. `input_`: select's {signer?, keepAlive?, now?}."""
  try:
    async with ctx.session.begin_nested():
      snapshot = await configuration.read_bank_configuration(ctx.session, ctx.company_id, row["id"])
  except Exception as error:
    return database_failure(error)
  connection = snapshot["connection"]
  if aggregator_of(connection) != OPEN_PAYMENTS_AGGREGATOR:
    return refused("NOT_FOUND")
  if connection["status"] not in ("pending_selection", "active"):
    return refused("BANK_CONFIGURATION_CHANGED")
  existing = connection["accounts_data"] if isinstance(connection["accounts_data"], list) else []
  refusal = _selection_refusal(existing, selection)
  if refusal is not None:
    return refusal
  asked = {a["uid"]: a for a in selection}
  enabled = [a for a in existing if asked.get(a["uid"], {}).get("enabled") is True]
  if not enabled or len(enabled) > _MAX_ENABLED_ACCOUNTS:
    return refused("VALIDATION_ERROR", {"field": "accounts", "reason": "none_selected" if not enabled else "too_many"})
  planned = await _planned_selection(ctx, existing, enabled, asked)
  if isinstance(planned, OperationOutcome):
    return planned
  try:
    async with ctx.session.begin_nested():
      saved = await configuration.save_bank_account_selection(ctx.session, ctx.company_id, ctx.user_id, connection["id"], snapshot["token"], planned)
  except Exception as error:
    return database_failure(error)
  await _emit_quietly(
    ctx,
    BankConnectionAccountSelectionChanged(
      connection_id=connection["id"],
      bank_name=connection["bank_name"],
      previous_status=connection["status"],
      new_status=saved["status"],
      enabled_count=len(enabled),
      total_count=len(existing),
      user_id=str(ctx.user_id),
      company_id=str(ctx.company_id),
    ),
  )
  await _hand_over_enable_banking(ctx, row, connection, enabled)

  after = await _load_row(ctx, row["id"])
  view = connection_view(after or {**row, "status": saved["status"], "accounts_data": saved["accounts"]})
  if skip_initial_sync or connection["status"] != "pending_selection":
    return answered({"connection": view, "sync": None, "sync_pending": False})
  result = await _first_import(ctx, connection["id"], input_)
  synced = await _load_row(ctx, row["id"])
  return answered(
    {
      "connection": connection_view(synced) if synced else view,
      # The first import, when it finished inside the request; None when it runs on (sync_pending) or was not due.
      "sync": {"imported": result["imported"], "duplicates": result["duplicates"], "from": result["from_date"], "to": result["to_date"]}
      if result and result["ok"]
      else None,
      "sync_pending": not result,
    }
  )


async def _hand_over_enable_banking(ctx: OperationContext, row: Row, connection: Mapping[str, Any], enabled: Sequence[Mapping[str, Any]]) -> None:
  """The Enable Banking rows this connection takes over (bank_feed_handover): the one a switch named, and any whose every
  account this connection now reads, whichever door the connection came through. Each hands over its history now that the
  selection has adopted its cash rows, and is revoked. Its consent at Enable Banking lapses on its own; the Enable Banking paths
  never touch a revoked row. Every save asks, so a handover that failed is tried again by the next one."""
  attempt = row["consent_attempt"] or {}
  replaced = (attempt.get("selection") or {}).get("replace_connection_id") or attempt.get("replace_connection_id")
  try:
    async with ctx.session.begin_nested():
      live = await _rows(
        ctx,
        """SELECT id, aggregator, accounts_data FROM bank_connections
            WHERE company_id = CAST(:c AS uuid) AND status = ANY(:live) AND superseded_by IS NULL AND id <> CAST(:id AS uuid)""",
        live=list(LIVE_CONNECTION_STATUSES),
        id=connection["id"],
      )
    taken_over = enable_banking_rows_taken_over(reads=enabled, replaced=replaced, live=live)
  except DBAPIError as error:
    ctx.log.warning("enable banking rows to take over not read", connectionId=connection["id"], message=pg_error_message(error))
    taken_over = [replaced] if replaced else []
  for old in taken_over:
    try:
      async with ctx.session.begin_nested():
        handover = await supersession.supersede_enable_banking_connection(ctx.session, ctx.company_id, ctx.user_id, connection["id"], old)
    except (CashAccountRpcError, DBAPIError) as error:
      # The selection stands; the switch is reported, not undone.
      message = pg_error_message(error) if isinstance(error, DBAPIError) else str(error)
      ctx.log.warning("enable banking connection not superseded", connectionId=connection["id"], replaced=old, message=message)
      continue
    await _emit_superseded(ctx, handover["superseded"], connection["id"], connection["bank_name"])


async def _first_import(ctx: OperationContext, connection_id: str, input_: Mapping[str, Any]) -> dict[str, Any] | None:
  """The first import starts now, with the person present, so it gets the extended history window the bank serves right after
  the consent; past the wait it keeps going (keepAlive), and the cron retries whatever did not land. None when it did not answer
  in time (or at all).

  It has a session of its own on the request's engine: it can outlive the request, whose session is closed by then."""
  await _settle(ctx.session)
  outer = ctx.session
  db_context = current_db_context(outer)

  async def run() -> dict[str, Any]:
    async with AsyncSession(bind=outer.bind, expire_on_commit=False) as session:
      if db_context is not None:
        await set_session_context(session, db_context)
      result = await bank_feed_feed.run_open_payments_sync(
        session,
        {
          "companyId": ctx.company_id,
          "userId": ctx.user_id,
          "connectionId": connection_id,
          "log": feed_log,
          "trigger": "initial",
          "signer": input_.get("signer"),
          "now": input_.get("now"),
        },
      )
      await session.commit()
      return result

  task = asyncio.create_task(run())
  _running_imports.add(task)
  task.add_done_callback(_import_done)
  keep_alive = input_.get("keepAlive")
  await asyncio.wait({task}, timeout=(INITIAL_SYNC_ANSWER_MS if keep_alive else INITIAL_SYNC_WAIT_MS) / 1000)
  result = task.result() if task.done() and not task.cancelled() and task.exception() is None else None
  if not result and keep_alive:

    async def import_finished() -> None:
      await asyncio.wait({task})

    keep_alive(import_finished)
  return result


def _import_done(task: asyncio.Task[dict[str, Any]]) -> None:
  _running_imports.discard(task)
  if not task.cancelled() and (error := task.exception()) is not None:
    feed_log.error("first import of a bank connection failed", error)


async def select_bank_feed_accounts(ctx: OperationContext, input_: Mapping[str, Any]) -> OperationOutcome:
  """selectBankFeedAccounts. `input_`: {connectionId, accounts: [{uid, enabled, ledgerAccount?}], method?, signer?, returnTo?,
  returnOrigin?, returnToken?, keepAlive?, now?}. `keepAlive(work)` takes a no-argument coroutine function and awaits it after
  the response (the TS's `after()`). Svea's second consent may sign on the bank's page: `returnTo` / `returnOrigin` as for
  start; it answers `attempt`, the second consent to sign: poll the connection again, then call sync."""
  connect = bank_feed_connect.get_bank_feed_connect()
  if connect is None:
    return _closed("no_connector")
  row = await _load_row(ctx, input_["connectionId"])
  if row is None:
    return refused("NOT_FOUND")
  if row["status"] == "pending":
    return refused("BANK_CONSENT_NOT_READY")
  if row["status"] not in ("pending_selection", "active"):
    return refused("BANK_CONFIGURATION_CHANGED")
  if row["status"] == "pending_selection" and ((row["consent_attempt"] or {}).get("selection") or {}).get("listing_only") is True:
    return await _start_second_consent(ctx, connect, row, input_)
  return await _save_selection(ctx, row, input_["accounts"], input_)


async def _start_second_consent(ctx: OperationContext, connect: Any, row: Row, input_: Mapping[str, Any]) -> OperationOutcome:
  """Svea: the first consent only listed the accounts. A second consent naming the chosen ones is created and signed; the
  selection waits on the row and is saved when that consent is valid (poll_bank_feed_consent), which is also when the listing
  consent is ended."""
  accounts: Sequence[Mapping[str, Any]] = input_["accounts"]
  chosen = [a for a in accounts if a["enabled"]]
  if not chosen:
    return refused("VALIDATION_ERROR", {"field": "accounts", "reason": "none_selected"})
  existing = {a["uid"]: a for a in row["accounts_data"] or []}
  if any(a["uid"] not in existing for a in chosen):
    return refused("VALIDATION_ERROR", {"field": "accounts", "reason": "unknown_account"})
  ibans = [iban for a in chosen if (iban := normalize_iban(existing[a["uid"]].get("iban")))]
  if len(ibans) != len(chosen):
    return refused("VALIDATION_ERROR", {"field": "accounts", "reason": "iban_missing"})
  # The second signing is started the way the first was: on the bank's page when that is the only way it signs and the browser
  # said where to come back to, else with the person's method. The bank's details come from the adapter's cache.
  previous = row["consent_attempt"] or {}
  kept = previous.get("selection") or {}
  ret = _signing_return(input_.get("returnTo") or kept.get("return_to") or previous.get("return_to"), input_)
  method = input_.get("method") or kept.get("method") or "qr"
  if row["bic"]:
    try:
      bank = await connect.get_bank_details(str(ctx.company_id), row["bic"])
      if bank.get("decoupled") is False and bank.get("redirect") is True:
        method = "redirect"
    except Exception:
      ctx.log.info("bank details not read before the second consent; the person's method stands", connectionId=row["id"])
  # Without a return there is no way back from the bank's page: refused before a consent exists.
  if method == "redirect" and ret is None:
    return RETURN_REQUIRED
  party = await _party_for(ctx, row, input_.get("signer") or UNATTENDED_SIGNER, require_signer=True)
  if not party["ok"]:
    return _party_refused(party)
  now = _now(input_)
  # The second consent replaces the listing one: Connect keeps the listing consent live while the second signs and ends it once
  # that is valid, so a failed second attempt never leaves the company without bank access. A Connect that does not take
  # replacements refuses over the company's one bank connection: the listing consent is then ended first, as before, and the
  # accounts it listed stay on the row, so a second consent that fails is created again from them without listing anew.
  listing = _listing_consent(ctx, connect, row["id"], party["party"], row["session_id"]) if row["session_id"] else None
  try:
    created = await _create_consent_replacing(
      ctx,
      connect,
      {
        "party": consent_party_for(party["party"], method),
        "validUntil": valid_until_requested(now),
        "accounts": [{"iban": iban} for iban in ibans],
      },
      listing,
    )
  except Exception as error:
    return provider_failure(error, ctx.log)
  await _remember_consent_psu(ctx, row["id"], party)
  attempt = {
    "method": method,
    "state": "pending",
    "started_at": iso_ms(now),
    "listing_only": False,
    # finalize_open_payments_consent keeps only these top-level facts for the selection step, as from the first consent: nested
    # under `selection` alone, the switch's row and the history window were lost.
    "replace_connection_id": kept.get("replace_connection_id"),
    "extended_history_days": kept.get("extended_history_days"),
    "listing_consent_id": row["session_id"],
    "return_to": ret.surface if ret else None,
    "selection": {
      **kept,
      "listing_only": False,
      "method": method,
      "accounts": [{"uid": a["uid"], "enabled": a["enabled"], "ledger_account": a.get("ledgerAccount")} for a in accounts],
    },
  }
  chosen_uids = {a["uid"] for a in chosen}
  await _write_attempt(
    ctx,
    row,
    {
      "session_id": created["consentId"],
      "consent_expires": consent_expires_at(created["validUntil"]),
      "status": "pending",
      "authorization_id": None,
      "accounts_data": [{**a, "enabled": a["uid"] in chosen_uids} for a in row["accounts_data"] or []],
      "consent_attempt": attempt,
    },
  )
  signing = {**row, "session_id": created["consentId"], "status": "pending", "consent_attempt": attempt}
  started = await _start_signing(ctx, connect, signing, party["party"], method, ret)
  if not started.ok:
    return started
  return answered(
    {
      "connection": connection_view({**row, "status": "pending", "session_id": created["consentId"]}),
      "sync": None,
      "sync_pending": False,
      "attempt": started.data["attempt"],
    }
  )


async def sync_bank_feed_connection(ctx: OperationContext, input_: Mapping[str, Any]) -> OperationOutcome:
  """syncBankFeedConnection: "Synka nu", one read of the connection with the person present. `input_`: {connectionId, signer,
  now?}. The first read after selection takes the extended window."""
  if bank_feed_connect.get_bank_feed_connect() is None:
    return _closed("no_connector")
  if not is_uuid(input_["connectionId"]):
    return refused("NOT_FOUND", {"connection_id": input_["connectionId"]})
  result = await bank_feed_feed.run_open_payments_sync(
    ctx.session,
    {
      "companyId": ctx.company_id,
      "userId": ctx.user_id,
      "connectionId": input_["connectionId"],
      "log": feed_log,
      "trigger": "manual",
      "signer": input_["signer"],
      "now": input_.get("now"),
    },
  )
  if result["ok"]:
    return answered(result)
  return refused(result["code"], {key: value for key, value in result.items() if key not in ("ok", "code")})


def _consent_already_gone(error: BaseException) -> bool:
  """The provider's answer that the consent is no longer there to end: over (expired, revoked or rejected at the bank) or unknown
  to it. Nothing is left live to hold the company's place or to be billed, and asking again never answers otherwise."""
  return isinstance(error, ConsentOverError) or (isinstance(error, BankFeedRefusedError) and error.code == BANK_FEED_NOT_FOUND)


async def _end_removed_consent(ctx: OperationContext, connect: Any, row: Mapping[str, Any], consent_id: str) -> RemovedConsentOutcome:
  """endRemovedConsent: ends the consent of a removed connection at the bank, under the claim that fences a new holder while the
  call is out: 'ended' now, 'already_ended' earlier or, by the provider's answer, no longer there (_consent_already_gone),
  'busy' while another call holds the claim, 'failed' when the bank, Connect or the claim did not answer (the consent may still
  be live)."""
  namespace = AGGREGATOR_SESSION_NAMESPACE["open_payments"]
  try:
    async with ctx.session.begin_nested():
      claim: Any = await bank_session_revocation.claim_bank_session_revocation(ctx.session, namespace, consent_id)
    await _settle(ctx.session)
    if claim["claimed"] is not True:
      return "already_ended" if claim["reason"] == "already-revoked" else "busy"
    outcome: RemovedConsentOutcome = "failed"
    party = await _party_for(ctx, row, UNATTENDED_SIGNER)
    if party["ok"]:
      try:
        await connect.revoke_consent(str(ctx.company_id), {"party": party["party"], "consentId": consent_id})
        outcome = "ended"
      except Exception as error:
        outcome = "already_ended" if _consent_already_gone(error) else "failed"
    # The bank's answer stands even when recording it fails; the claim's lease then runs out.
    try:
      async with ctx.session.begin_nested():
        await bank_session_revocation.finish_bank_session_revocation(ctx.session, namespace, consent_id, claim["token"], outcome != "failed")
      await _settle(ctx.session)
    except DBAPIError as error:
      ctx.log.warning("bank consent revocation outcome not recorded", connectionId=row["id"], message=pg_error_message(error))
  except Exception as error:
    ctx.log.warning("bank consent not ended at the bank", connectionId=row["id"], message=str(error))
    return "failed"
  if outcome == "failed":
    ctx.log.warning("bank consent not ended at the bank", connectionId=row["id"])
  return outcome


async def _mark_unended_consent(ctx: OperationContext, row: Mapping[str, Any], consent_id: str | None) -> None:
  """markUnendedConsent: the removed connection's consent, kept on the row while the bank has not ended it; None clears it once
  it has."""
  attempt = {key: value for key, value in (row["consent_attempt"] or {}).items() if key != "unended_consent_id"}
  if consent_id:
    attempt["unended_consent_id"] = consent_id
  try:
    async with ctx.session.begin_nested():
      await ctx.session.execute(
        text("""UPDATE bank_connections SET consent_attempt = CAST(:attempt AS jsonb)
                 WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND aggregator = :aggregator AND status = 'revoked'"""),
        {"attempt": json.dumps(attempt), "id": row["id"], "c": str(ctx.company_id), "aggregator": OPEN_PAYMENTS_AGGREGATOR},
      )
    await _settle(ctx.session)
  except DBAPIError as error:
    ctx.log.warning("unended bank consent not recorded", connectionId=row["id"], message=pg_error_message(error))


async def end_unended_consent(ctx: OperationContext, connect: Any, removed: Mapping[str, Any]) -> RemovedConsentOutcome | None:
  """endUnendedConsent: asks once more to end the consent a removed connection still names (consent_attempt.unended_consent_id),
  and clears it from the row once it is ended or already gone. One the bank still does not end stays named, its refusal on the
  revocation claim. The connect path (_release_held_consents) and the daily retry both end them here. None when the row names
  no consent. `removed`: {id, bic, affiliated_aspsp_id, psu_type, consent_attempt}."""
  consent_id = (removed["consent_attempt"] or {}).get("unended_consent_id")
  if not consent_id:
    return None
  outcome = await _end_removed_consent(ctx, connect, removed, consent_id)
  if outcome in ("ended", "already_ended"):
    await _mark_unended_consent(ctx, removed, None)
  return outcome


async def _release_held_consents(ctx: OperationContext, connect: Any, renewed: Row | None) -> bool:
  """releaseHeldConsents: frees the company's one place at Connect (one bank connection per company: an active consent holds it
  until ended, an unsigned one for 15 minutes) from consents the company no longer needs: the consent a renewal replaces, and
  the consents of removed connections the bank did not end at the time. Called when Connect refuses a new consent over that
  limit. True when a consent was ended now, so asking again can succeed."""
  freed = False
  # The renewal's own consent: the person asked for a new one in its place, and the new one supersedes the row once it is valid.
  if renewed and renewed["session_id"]:
    party = await _party_for(ctx, renewed, UNATTENDED_SIGNER)
    if party["ok"]:
      try:
        await connect.revoke_consent(str(ctx.company_id), {"party": party["party"], "consentId": renewed["session_id"]})
        freed = True
      except Exception:
        freed = False
    if not freed:
      ctx.log.warning("renewed bank consent not ended before the new one", connectionId=renewed["id"])
  try:
    async with ctx.session.begin_nested():
      removed = await _rows(
        ctx,
        """SELECT id, bic, affiliated_aspsp_id, psu_type, consent_attempt FROM bank_connections
            WHERE company_id = CAST(:c AS uuid) AND aggregator = :aggregator AND status = 'revoked'
              AND consent_attempt->>'unended_consent_id' IS NOT NULL""",
      )
  except DBAPIError as error:
    ctx.log.warning("removed connections with a live consent not read", message=pg_error_message(error))
    return freed
  for row in removed:
    if await end_unended_consent(ctx, connect, row) == "ended":
      freed = True
  return freed


async def disconnect_bank_feed_connection(ctx: OperationContext, connection_id: str) -> OperationOutcome:
  """disconnectBankFeedConnection: remove the connection and end its consent at the bank."""
  row = await _load_row(ctx, connection_id)
  if row is None:
    return refused("NOT_FOUND")
  try:
    async with ctx.session.begin_nested():
      snapshot = await configuration.read_bank_configuration(ctx.session, ctx.company_id, connection_id)
      released = await configuration.disconnect_bank_connection(ctx.session, ctx.company_id, ctx.user_id, connection_id, snapshot["token"])
  except Exception as error:
    return database_failure(error)
  await _settle(ctx.session)

  # The local disconnect stands. Ending the consent at the bank is best effort; one the bank did not end stays on the row,
  # because Connect keeps counting it as the company's bank connection: the next attempt ends it.
  connect = bank_feed_connect.get_bank_feed_connect()
  if released["session_id"] and row["bic"] and connect is not None:
    outcome = await _end_removed_consent(ctx, connect, row, released["session_id"])
    if outcome == "failed":
      await _mark_unended_consent(ctx, row, released["session_id"])
  await _emit_quietly(
    ctx,
    BankConnectionRevoked(connection_id=str(connection_id), bank_name=released["bank_name"], user_id=str(ctx.user_id), company_id=str(ctx.company_id)),
  )
  return answered({"connection_id": str(connection_id)})
