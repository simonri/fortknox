"""Connecting a company's mailbox (receiving) and the company as a sender, for both providers (port of
src/lib/digital-mailboxes/connect.ts). The routes gate on the company admin and call these.

Kivra: the company activates Fortknox at Kivra (partner-adapted onboarding, a Kivra-hosted page), so connecting here records the intent
(pending) and hands back the link; the activation arrives as the integration.created webhook, or the sync finds the company by its
organisationsnummer. Kivra knows the company only by that number, which in Fortknox is typed, so every door that makes a company the
reader first asks kivra_ownership_refusal.

Billo: Fortknox creates the company's Billo business mailbox itself, with the company's details and the admin as its representative.
Billo requires the representative's personnummer; it is read from the admin's own BankID login, never typed, so only a BankID-verified
admin can create one.

Neither provider has a business mailbox for an enskild firma (its organisationsnummer is the owner's personnummer), so receiving is
offered to legal persons only.

A ConnectOutcome is `{"ok": True, "data": ...}` or `{"ok": False, "code": <DIGITAL_MAILBOX_*>, "reason"?: str}`; a connection is a
digital_mailbox_connections row (connections.py)."""

import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.bankid_signer import signer_personal_number_from_bankid_login
from api.common.invariants.org_number import is_legal_person_org_number, normalize_org_number, org_number_key
from api.common.js_error import error_message
from api.common.js_regex import js_re
from api.common.observability.redact import iso_string
from api.common.zod import js_trim
from api.company_lookup import service as company_lookup
from api.notifications import repository
from api.notifications.digital_mailboxes import connections, providers
from api.notifications.digital_mailboxes.billo import BILLO_ALREADY_ENROLLED
from api.notifications.digital_mailboxes.connections import Connection
from api.notifications.digital_mailboxes.http import DigitalMailboxApiError
from api.notifications.digital_mailboxes.identifiers import org_number_from_vat_number
from api.notifications.digital_mailboxes.kivra import KIVRA_SENDER_ELSEWHERE
from api.notifications.digital_mailboxes.logs import CallerLog, log_info, log_warning
from api.notifications.digital_mailboxes.types import DIGITAL_MAILBOX_PROVIDERS, DigitalMailboxProviderId
from api.settings import settings

type ConnectOutcome = dict[str, Any]

_WHITESPACE = js_re(r"\s")
_HTTPS = js_re(r"^https:\/\/", "i")


def _now() -> str:
  return iso_string(datetime.now(UTC))


def _refused(code: str, reason: str | None = None) -> ConnectOutcome:
  return {"ok": False, "code": code} if reason is None else {"ok": False, "code": code, "reason": reason}


def _connected(data: Any) -> ConnectOutcome:
  return {"ok": True, "data": data}


async def load_company_identity(session: AsyncSession, company_id: UUID | str) -> dict[str, Any] | None:
  """`{companyId, name, orgNumber (ten digits), addressLine1, postalCode, city, isSandbox}` from company_settings."""
  row = await repository.read_company_identity(session, company_id)
  if row is None:
    return None
  return {
    "companyId": str(company_id),
    "name": js_trim(row["company_name"] or ""),
    "orgNumber": normalize_org_number(row["org_number"]),
    "addressLine1": js_trim(row["address_line1"] or "") or None,
    "postalCode": _WHITESPACE.sub("", row["postal_code"] or "") or None,
    "city": js_trim(row["city"] or "") or None,
    "isSandbox": row["is_sandbox"] is True,
  }


def _receiving_gate(identity: dict[str, Any] | None) -> str | None:
  if not identity:
    return "DIGITAL_MAILBOX_ORG_NUMBER_MISSING"
  # The demo company never reaches a provider: it would open a real mailbox.
  if identity["isSandbox"]:
    return "DIGITAL_MAILBOX_SANDBOX"
  if not identity["orgNumber"] or not identity["name"]:
    return "DIGITAL_MAILBOX_ORG_NUMBER_MISSING"
  # Neither Kivra Företag nor Billo's business mailbox takes an enskild firma's personnummer.
  if not is_legal_person_org_number(identity["orgNumber"]):
    return "DIGITAL_MAILBOX_SOLE_TRADER_UNSUPPORTED"
  return None


# Kivra


async def kivra_ownership_refusal(session: AsyncSession, *, company_id: UUID | str, org_number: str, connected_by: UUID | str | None) -> str | None:
  """Why a company may not become the reader of the Kivra Företag inbox of `org_number`; None when it may. Asked by every door that
  makes a company the reader: the admin's connect, the activation of a waiting row (sync, cron) and Kivra's integration.created.

    - A firmatecknare of the number proved it with their own BankID (bankid_signatory_proof): the person who connected, while still a
      member of the company, or, when the activation began at Kivra and nobody in Fortknox connected, a current member of the company.
    - No other live company in Fortknox holds the number: with two, Kivra's company cannot be told apart, so neither is made the reader.

  The proof is asked first, so only a proven firmatecknare learns that another company in Fortknox holds the number."""
  # A connector read from a waiting row counts only while still a member of the company.
  members = await repository.read_member_user_ids(session, company_id)
  people = [user_id for user_id in members if user_id == str(connected_by)] if connected_by else members
  proof = await company_lookup.bankid_signatory_proof(session, people, org_number)
  if proof == "no_bankid":
    return "DIGITAL_MAILBOX_SIGNATORY_BANKID_REQUIRED"
  if proof == "not_signatory":
    return "DIGITAL_MAILBOX_NOT_SIGNATORY"
  # The company itself not among them (archived, or its number changed) is refused as well.
  if await _companies_with_org_number(session, org_number) != [str(company_id)]:
    return "DIGITAL_MAILBOX_ORG_NUMBER_SHARED"
  return None


async def connect_kivra_receive(session: AsyncSession, *, company_id: UUID, user_id: UUID, log: CallerLog) -> ConnectOutcome:
  """Start (or resume) reading the company's Kivra Företag inbox: data is `{connection, onboardingUrl}`, the URL where the admin
  activates Fortknox at Kivra, None once the activation is seen. Looks the company up at once: a company that already activated Fortknox
  at Kivra is active without a round trip through the onboarding page. The admin who connects must be a firmatecknare of the company
  (kivra_ownership_refusal)."""
  if not providers.is_digital_mailbox_enabled(company_id):
    return _refused("DIGITAL_MAILBOX_NOT_CONFIGURED")
  kivra = providers.get_digital_mailbox_providers().get("kivra")
  if not kivra or not kivra["receiver"]:
    return _refused("DIGITAL_MAILBOX_NOT_CONFIGURED")
  identity = await load_company_identity(session, company_id)
  refusal = _receiving_gate(identity)
  if refusal or not identity:
    return _refused(refusal or "DIGITAL_MAILBOX_ORG_NUMBER_MISSING")

  existing = await connections.get_connection(session, company_id, "kivra")
  if existing and existing["receive_state"] == "active":
    return _connected({"connection": existing, "onboardingUrl": None})

  org_number = identity["orgNumber"]
  ownership = await kivra_ownership_refusal(session, company_id=company_id, org_number=org_number, connected_by=user_id)
  if ownership:
    log_info(log, "kivra connect refused", companyId=str(company_id), code=ownership)
    return _refused(ownership)

  connection = await connections.upsert_connection(
    session,
    company_id,
    "kivra",
    {
      "receive_state": "pending",
      "account_ref": None,
      "receive_connected_by": user_id,
      "receive_connected_at": _now(),
      "receive_since": connections.receive_since_from(),
      "receive_ended_at": None,
      "last_error": None,
      "last_error_at": None,
    },
  )
  connection = await _look_up_kivra_company(session, kivra, connection, org_number, log) or connection
  onboarding_url = None if connection["receive_state"] == "active" else kivra["config"]["onboardingUrl"]
  return _connected({"connection": connection, "onboardingUrl": onboarding_url})


async def activate_pending_kivra(session: AsyncSession, kivra: dict[str, Any], connection: Connection, org_number: str, log: CallerLog) -> ConnectOutcome:
  """A pending Kivra row becomes active once Kivra lists the company for Fortknox, and only while the company may read that inbox
  (kivra_ownership_refusal, asked before Kivra is): a row that waits from before the check, or whose company has since lost the right,
  stays waiting, unchanged, and the refusal is answered. Otherwise data is the updated row, or None while Kivra does not list it yet (or
  the lookup failed, which is recorded on the row)."""
  if not kivra["receiver"]:
    return _connected(None)
  refusal = await kivra_ownership_refusal(session, company_id=connection["company_id"], org_number=org_number, connected_by=connection["receive_connected_by"])
  if refusal:
    log_info(log, "kivra activation held back", companyId=connection["company_id"], code=refusal)
    return _refused(refusal)
  return _connected(await _look_up_kivra_company(session, kivra, connection, org_number, log))


async def _look_up_kivra_company(session: AsyncSession, kivra: dict[str, Any], connection: Connection, org_number: str, log: CallerLog) -> Connection | None:
  """Ask Kivra for the company and activate the row when it is listed. The caller has asked kivra_ownership_refusal."""
  try:
    company_key = await kivra["receiver"].find_company_key(org_number)
  except Exception as err:
    log_warning(log, "kivra company lookup failed", companyId=connection["company_id"], reason=error_message(err))
    await connections.update_connection(session, connection, connections.connection_error(error_message(err)))
    return None
  return await _activate_kivra_connection(session, connection, company_key, log) if company_key else None


async def _activate_kivra_connection(session: AsyncSession, connection: Connection, company_key: str, log: CallerLog) -> Connection | None:
  try:
    async with session.begin_nested():
      return await connections.upsert_connection(
        session,
        connection["company_id"],
        "kivra",
        {
          "receive_state": "active",
          "account_ref": company_key,
          "receive_since": connection["receive_since"] or connections.receive_since_from(),
          "receive_connected_at": connection["receive_connected_at"] or _now(),
          "last_error": None,
          "last_error_at": None,
        },
      )
  except Exception as err:
    # The one-reader index: another company already reads this Kivra inbox.
    log_warning(log, "kivra activation refused", companyId=connection["company_id"], reason=error_message(err))
    taken = connections.connection_error("Kivra-brevlådan läses redan av ett annat företag i Fortknox.")
    await connections.update_connection(session, connection, taken)
    return None


async def on_kivra_integration_created(session: AsyncSession, event: dict[str, Any], log: CallerLog) -> str | None:
  """Kivra's integration.created (`{companyKey, vatNumber}`): the company activated Fortknox. Bound to the one live company with that
  organisationsnummer, and only when it may read the inbox (kivra_ownership_refusal): its waiting row when someone connected from
  Fortknox, else a new row (activation started from Kivra's own partner list). A company that already reads it is answered unchanged.
  Answers the company id it bound, or None when it bound none."""
  org_number = org_number_from_vat_number(event["vatNumber"])
  if not org_number:
    log_warning(log, "kivra integration.created without a usable vat_number")
    return None
  candidates = await _companies_with_org_number(session, org_number)
  if not candidates:
    log_warning(log, "kivra integration.created matches no company")
    return None
  started = await connections.list_started_receiving(session, "kivra", candidates)
  already = next((row for row in started if row["receive_state"] == "active"), None)
  if already:
    return str(already["company_id"])

  if len(candidates) != 1:
    log_warning(log, "kivra integration.created matches no single company", candidates=len(candidates))
    return None
  company_id = candidates[0]
  pending = started[0] if started else None
  refusal = await kivra_ownership_refusal(
    session, company_id=company_id, org_number=org_number, connected_by=pending["receive_connected_by"] if pending else None
  )
  if refusal:
    log_warning(log, "kivra integration.created not bound", companyId=company_id, code=refusal)
    return None
  target = pending or await connections.upsert_connection(
    session,
    company_id,
    "kivra",
    {"receive_state": "pending", "receive_since": connections.receive_since_from(), "receive_connected_at": _now()},
  )
  activated = await _activate_kivra_connection(session, target, event["companyKey"], log)
  return str(activated["company_id"]) if activated else None


async def on_kivra_integration_deleted(session: AsyncSession, company_key: str) -> int:
  """Kivra's integration.deleted: the company switched Fortknox off at Kivra. Answers how many connections it ended."""
  return await connections.end_receiving(session, "kivra", company_key)


async def _companies_with_org_number(session: AsyncSession, org_number: str) -> list[str]:
  """Live (not archived, not sandbox) companies whose organisationsnummer (company_settings) is `org_number`, in any form it is stored
  in: 10 or 12 digits, with or without a hyphen or spaces. Every such form keeps the number's last four digits together, so those narrow
  the read and the shared key (org_number_key) decides."""
  key = org_number_key(org_number)
  if not key:
    return []
  rows = await repository.read_live_companies_by_org_number_ending(session, key[6:])
  return [str(row["company_id"]) for row in rows if row["is_sandbox"] is not True and org_number_key(row["org_number"]) == key]


# Billo


async def billo_representative_preview(session: AsyncSession, user_id: UUID) -> dict[str, Any]:
  """What the create dialog shows before anything leaves Fortknox: `{name, hasBankIdPersonnummer}`, only that a BankID personnummer is on
  file, never the number."""
  rows = (await repository.read_bankid_name(session, user_id)).rows
  if not rows:
    return {"name": None, "hasBankIdPersonnummer": False}
  name = js_trim(" ".join(part for part in (rows[0]["given_name"], rows[0]["surname"]) if part))
  return {"name": name or None, "hasBankIdPersonnummer": bool(await signer_personal_number_from_bankid_login(session, user_id))}


async def connect_billo_receive(session: AsyncSession, *, company_id: UUID, user_id: UUID, representative: dict[str, str], log: CallerLog) -> ConnectOutcome:
  """Create the company's Billo business mailbox with `representative` (`{email, phone}`, the phone in E.164) and start reading it; data
  is the connection."""
  if not providers.is_digital_mailbox_enabled(company_id):
    return _refused("DIGITAL_MAILBOX_NOT_CONFIGURED")
  billo = providers.get_digital_mailbox_providers().get("billo")
  if not billo or not billo["receiver"]:
    return _refused("DIGITAL_MAILBOX_NOT_CONFIGURED")
  identity = await load_company_identity(session, company_id)
  refusal = _receiving_gate(identity)
  if refusal or not identity:
    return _refused(refusal or "DIGITAL_MAILBOX_ORG_NUMBER_MISSING")
  if not identity["addressLine1"] or not identity["postalCode"] or not identity["city"]:
    return _refused("DIGITAL_MAILBOX_ADDRESS_MISSING")

  existing = await connections.get_connection(session, company_id, "billo")
  if existing and existing["receive_state"] == "active":
    return _refused("DIGITAL_MAILBOX_ALREADY_CONNECTED")

  personnummer = await signer_personal_number_from_bankid_login(session, user_id)
  preview = await billo_representative_preview(session, user_id)
  if not personnummer or not preview["name"]:
    return _refused("DIGITAL_MAILBOX_BANKID_REQUIRED")

  try:
    enrolment = await billo["receiver"].create_business_mailbox(
      {
        "orgNumber": identity["orgNumber"],
        "companyName": identity["name"],
        "addressLine1": identity["addressLine1"],
        "postalCode": identity["postalCode"],
        "city": identity["city"],
        "representative": {
          "name": preview["name"],
          "personnummer": personnummer,
          "email": representative["email"],
          "phone": representative["phone"],
        },
      }
    )
  except Exception as err:
    reason = error_message(err)
    log_warning(log, "billo mailbox creation failed", companyId=str(company_id), reason=reason)
    # create_business_mailbox already took over our own earlier enrolment, so a conflict left standing is another partner's.
    elsewhere = isinstance(err, DigitalMailboxApiError) and err.kind == "conflict" and err.provider_code == BILLO_ALREADY_ENROLLED
    return _refused("DIGITAL_MAILBOX_ALREADY_ENROLLED_ELSEWHERE" if elsewhere else "DIGITAL_MAILBOX_PROVIDER_FAILED", reason)

  await _ensure_billo_webhook(billo, log)

  now = _now()
  connection = await connections.upsert_connection(
    session,
    company_id,
    "billo",
    {
      "receive_state": "active",
      "account_ref": enrolment["partnerCustomerId"],
      "mailbox_ref": enrolment["enrollmentId"],
      "receive_connected_by": user_id,
      "receive_connected_at": now,
      # Billo shows only what arrives after the enrolment.
      "receive_since": now,
      "receive_ended_at": None,
      "last_error": None,
      "last_error_at": None,
      "provider_meta": {
        **((existing or {}).get("provider_meta") or {}),
        "enrolment_status": enrolment["status"],
        "customer_number": enrolment["customerNumber"],
        "billo_address": enrolment["billoAddress"],
        "mandate": "not_required",
        "consented_by": str(user_id),
        "consented_at": now,
      },
    },
  )
  return _connected(connection)


_billo_webhook_registered = False


async def _ensure_billo_webhook(billo: dict[str, Any], log: CallerLog) -> None:
  """Billo delivers new-document events to one webhook on Fortknox's partner customer, for every company enrolled under it, registered
  with BILLO_WEBHOOK_URL and BILLO_WEBHOOK_SECRET (an upsert, so repeating it is harmless). Done once per process when a mailbox is
  created; without the two settings the cron sweep alone reads the mailboxes. Never fails the connection."""
  global _billo_webhook_registered
  url = js_trim(settings.BILLO_WEBHOOK_URL)
  secret = billo["config"]["webhookSecret"]
  if _billo_webhook_registered or not url or not secret or not _HTTPS.search(url):
    return
  try:
    await billo["receiver"].register_webhook(url, secret)
    _billo_webhook_registered = True
  except Exception as err:
    log_warning(log, "billo webhook registration failed; the sweep reads the mailboxes", reason=error_message(err))


# Both providers


async def disconnect_receive(session: AsyncSession, *, company_id: UUID, provider: DigitalMailboxProviderId, log: CallerLog) -> Connection | None:
  """Stop reading the mailbox: the connection after it, None when there is none. Billo's enrolment is ended at Billo too, and a refusal
  there raises; Kivra's is the company's own to switch off at Kivra."""
  connection = await connections.get_connection(session, company_id, provider)
  if not connection or connection["receive_state"] in ("off", "ended"):
    return connection
  if provider == "billo" and connection["account_ref"] and connection["mailbox_ref"]:
    billo = providers.get_digital_mailbox_providers().get("billo")
    if billo and billo["receiver"]:
      await billo["receiver"].disconnect({"accountRef": connection["account_ref"], "mailboxRef": connection["mailbox_ref"]})
  return await connections.upsert_connection(session, company_id, provider, {"receive_state": "ended", "receive_ended_at": _now()})


async def activate_sending(session: AsyncSession, *, company_id: UUID, user_id: UUID, provider: DigitalMailboxProviderId, log: CallerLog) -> ConnectOutcome:
  """Register the company as a sender (tenant) at the provider, so its invoices and payslips can go to recipients' mailboxes; data is the
  connection. Idempotent: an active sender is answered as it is."""
  if not providers.is_digital_mailbox_enabled(company_id):
    return _refused("DIGITAL_MAILBOX_NOT_CONFIGURED")
  sender = (providers.get_digital_mailbox_providers().get(provider) or {}).get("sender")
  if not sender:
    return _refused("DIGITAL_MAILBOX_NOT_CONFIGURED")
  identity = await load_company_identity(session, company_id)
  if not identity or not identity["orgNumber"] or not identity["name"]:
    return _refused("DIGITAL_MAILBOX_ORG_NUMBER_MISSING")
  if identity["isSandbox"]:
    return _refused("DIGITAL_MAILBOX_SANDBOX")

  existing = await connections.get_connection(session, company_id, provider)
  if existing and existing["send_state"] == "active" and existing["tenant_ref"]:
    return _connected(existing)

  # A request already waiting is asked about, not made again.
  waiting = connections.sender_request_of(existing)
  check = getattr(sender, "check_sender_request", None)
  try:
    if waiting and waiting["status"] == "pending" and check:
      registration = await check(waiting["ref"])
    else:
      registration = await sender.register_sender({"orgNumber": identity["orgNumber"], "name": identity["name"]})
  except Exception as err:
    reason = error_message(err)
    log_warning(log, "digital mailbox sender registration failed", companyId=str(company_id), provider=provider, reason=reason)
    # The company sends through another service and the provider would not take the access request: retrying will not help.
    elsewhere = isinstance(err, DigitalMailboxApiError) and err.kind == "conflict" and err.provider_code == KIVRA_SENDER_ELSEWHERE
    return _refused("DIGITAL_MAILBOX_SENDER_ELSEWHERE" if elsewhere else "DIGITAL_MAILBOX_PROVIDER_FAILED", reason)

  patch = _sender_registration_patch(existing, registration, str(user_id))
  connection = await connections.upsert_connection(session, company_id, provider, patch)
  return _refused("DIGITAL_MAILBOX_SENDER_REQUEST_REJECTED") if registration["status"] == "rejected" else _connected(connection)


def _sender_registration_patch(existing: Connection | None, registration: dict[str, str], requested_by: str | None) -> dict[str, Any]:
  """What the connection records of where the sender registration stands. Active switches sending on and drops any access request; pending
  and rejected keep send_state as it was and record the request in provider_meta, the rest of which is kept. `requested_by` is who asked
  for sending: the admin, or for the cron the admin who made the request."""
  meta = (existing or {}).get("provider_meta") or {}
  if registration["status"] == "active":
    return {
      "send_state": "active",
      "tenant_ref": registration["tenantRef"],
      "send_activated_by": requested_by,
      "send_activated_at": _now(),
      "provider_meta": connections.without_sender_request(meta),
    }
  earlier = connections.sender_request_of(existing)
  ref = registration["requestRef"]
  request = {
    "ref": ref,
    "status": registration["status"],
    # The same request keeps the time it was first made.
    "requested_at": earlier["requested_at"] if earlier and earlier["ref"] == ref and earlier["requested_at"] else _now(),
    "requested_by": requested_by,
  }
  return {"provider_meta": {**meta, connections.SENDER_REQUEST_KEY: request}}


async def check_pending_sender_requests(
  session: AsyncSession, *, log: CallerLog, budget_ms: float = 60_000, now_ms: Callable[[], float] = lambda: time.time() * 1000
) -> dict[str, Any]:
  """The cron's follow-up of access requests that wait for the provider: an accepted one switches sending on, as if the admin had
  switched it on then. Kivra has no webhook for these, so asking is the only way to learn. Answers `{checked, activated, rejected,
  deferred, errors: [{companyId, provider, reason}]}`; deferred are the requests not asked about within this run's budget, which the next
  run asks."""
  deadline = now_ms() + budget_ms
  summary: dict[str, Any] = {"checked": 0, "activated": 0, "rejected": 0, "deferred": 0, "errors": []}
  configured = providers.get_digital_mailbox_providers()
  checks = {provider: getattr((configured.get(provider) or {}).get("sender"), "check_sender_request", None) for provider in DIGITAL_MAILBOX_PROVIDERS}
  if not any(checks.values()):
    return summary
  rows = await connections.list_pending_sender_connections(session)
  for index, row in enumerate(rows):
    if now_ms() > deadline:
      summary["deferred"] = len(rows) - index
      break
    provider, company_id = row["provider"], row["company_id"]
    check, request = checks[provider], connections.sender_request_of(row)
    if not check or not request or request["status"] != "pending" or not providers.is_digital_mailbox_enabled(company_id):
      continue
    summary["checked"] += 1
    try:
      registration = await check(request["ref"])
      if registration["status"] == "pending":
        continue
      # Written only onto the row as it was read: an admin who switched sending off while Kivra answered has dropped the request, and an
      # acceptance must not switch it back on. The next run asks again about a row that moved on.
      async with session.begin_nested():
        patch = _sender_registration_patch(row, registration, request["requested_by"])
        written = await connections.update_connection_if_unchanged(session, row, patch)
      if not written:
        continue
      summary["activated" if registration["status"] == "active" else "rejected"] += 1
      log_info(log, "digital mailbox sender access request decided", companyId=company_id, provider=provider, status=registration["status"])
    except Exception as err:
      summary["errors"].append({"companyId": company_id, "provider": provider, "reason": error_message(err)})
  return summary


async def deactivate_sending(session: AsyncSession, *, company_id: UUID, provider: DigitalMailboxProviderId) -> Connection | None:
  """Stop sending through the provider: the connection after it, None when there is none. The tenant stays at the provider; nothing more
  goes through it from Fortknox. An access request still waiting is dropped, so an acceptance later does not switch sending on."""
  connection = await connections.get_connection(session, company_id, provider)
  if connection and connections.sender_request_of(connection):
    # send_state as read (never active here): should the cron have accepted the request since the read, this write still leaves sending
    # off.
    patch = {"send_state": connection["send_state"], "provider_meta": connections.without_sender_request(connection["provider_meta"])}
    return await connections.upsert_connection(session, company_id, provider, patch)
  if not connection or connection["send_state"] != "active":
    return connection
  return await connections.upsert_connection(session, company_id, provider, {"send_state": "ended"})
