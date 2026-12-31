"""Per-company outbound sending domains (opt-in), the Resend side; port of
src/extensions/general/email/lib/sending-domains.ts.

A claim registers the domain in the platform's Resend account with the SENDING capability only; the company publishes
DKIM/SPF; once Resend reports it verified, api.mailer.invoice_sender starts using it.

No orphan adoption: the same Resend account holds the platform's own outbound domain(s), and binding a tenant's row to
an existing sending domain would hand them production sending infrastructure. A name that already exists in Resend is a
409, not an adoption.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_error import error_message
from api.common.logger import create_logger
from api.common.shared_types import CompanySendingDomainStatus
from api.common.structured_errors import get_error_entry
from api.common.zod import js_length, js_trim
from api.mail import repository
from api.mailer.domain_name import is_reserved_sender_domain, normalize_domain_name, normalize_sender_local_part
from api.supplier_invoices.resend_inbound import resend_request

log = create_logger("email-sending-domains")

type Row = dict[str, Any]


@dataclass(frozen=True, slots=True)
class SendingDomainDone:
  """`{ ok: true, data }`."""

  data: Row
  ok: Literal[True] = True


@dataclass(frozen=True, slots=True)
class SendingDomainRefused:
  """`{ ok: false, status, error, code? }`: `error` is the Swedish sentence for the customer."""

  status: int
  error: str
  code: str | None = None
  ok: Literal[False] = False


type SendingDomainResult = SendingDomainDone | SendingDomainRefused

# The shared Resend account has no domain left on its plan (crm#1288). The settings page keys its explanation on the
# code, and the operators' alert carries it.
SENDING_DOMAIN_CLAIM_PROVIDER_LIMIT = "SENDING_DOMAIN_CLAIM_PROVIDER_LIMIT"
# Every other Resend failure, by operation. The customer gets the registry's Swedish sentence under the code; Resend's
# own name, status and text are logged for us and never returned.
SENDING_DOMAIN_CLAIM_PROVIDER_ERROR = "SENDING_DOMAIN_CLAIM_PROVIDER_ERROR"
SENDING_DOMAIN_VERIFY_PROVIDER_ERROR = "SENDING_DOMAIN_VERIFY_PROVIDER_ERROR"
SENDING_DOMAIN_VERIFY_PROVIDER_DOMAIN_MISSING = "SENDING_DOMAIN_VERIFY_PROVIDER_DOMAIN_MISSING"
SENDING_DOMAIN_REMOVE_PROVIDER_ERROR = "SENDING_DOMAIN_REMOVE_PROVIDER_ERROR"

_NO_SENDING_DOMAIN = SendingDomainRefused(404, "Ingen avsändardomän är registrerad.")


def _describe_provider_error(error: Any) -> Row:
  """What Resend said (or what the call raised), for the log. Never for the response: its text is English, names
  provider internals, and once told a customer about our plan's domain count (crm#1288)."""
  if isinstance(error, Exception):
    return {"providerError": type(error).__name__, "providerStatus": None, "providerMessage": error_message(error)}
  shape = error or {}
  return {"providerError": shape.get("name"), "providerStatus": shape.get("statusCode"), "providerMessage": shape.get("message")}


def _provider_failure(code: str, message: str, context: Row, provider_error: Any) -> SendingDomainRefused:
  """A Resend failure as the customer sees it: the registry's sentence and status under its code. `alert` in the context
  marks the ones the operators must act on."""
  log.error(message, {**context, **_describe_provider_error(provider_error), "code": code})
  entry = get_error_entry(code)
  return SendingDomainRefused(
    status=entry.http_status if entry is not None else 502,
    code=code,
    error=entry.message_sv if entry is not None else "E-postleverantören svarade inte som väntat. Försök igen om en stund.",
  )


def _status_code(error: Mapping[str, Any] | None) -> Any:
  return error.get("statusCode") if error else None


_ALREADY_REGISTERED = re.compile(r"exist|registered already", re.IGNORECASE | re.ASCII)


def classify_domain_create_error(error: Mapping[str, Any] | None) -> Literal["already_registered", "plan_limit", "other"]:
  """Why Resend refused POST /domains, read from its documented error shape.

  - already_registered: documented as a 403 validation_error "The example.com domain has been registered already";
    "exist" is an older wording.
  - plan_limit: a plan cap is a 403 validation_error, and the only other one POST /domains documents is
    already_registered. The cap's own wording is not documented, so it is recognised by that shape, never by its text.
  - other: anything else (rate limit, outage, a request Resend found invalid)."""
  error = error or {}
  if _ALREADY_REGISTERED.search(error.get("message") or ""):
    return "already_registered"
  if error.get("statusCode") == 403 and error.get("name") == "validation_error":
    return "plan_limit"
  return "other"


# Public mailbox providers a company can never own. DNS verification is the real ownership gate: this list only fails
# fast with a clear message.
_PUBLIC_EMAIL_DOMAINS = frozenset(
  [
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "hotmail.se", "live.com", "live.se", "msn.com",
    "icloud.com", "me.com", "mac.com", "yahoo.com", "ymail.com", "protonmail.com", "proton.me", "fastmail.com",
    "gmx.com", "telia.com", "comhem.se", "spray.se", "passagen.se",
  ]
)  # fmt: skip


def validate_claimable_sending_domain(domain: str) -> str | None:
  """The Swedish refusal for a domain no tenant may claim (public mailbox providers and the platform's reserved domains,
  which resolve_invoice_sender enforces again at send time), or None when claimable."""
  if domain in _PUBLIC_EMAIL_DOMAINS:
    return "Publika e-postdomäner (t.ex. Gmail, Outlook) kan inte användas. Ange en domän som bolaget äger."
  if is_reserved_sender_domain(domain):
    return "Den här domänen är reserverad och kan inte användas som avsändardomän."
  return None


def _resend_name_matches_row(resend_name: str | None, row_domain: str) -> bool:
  """Resend's view of a domain must be the domain our row claims. A tenant can delete and re-insert its pending row
  while a claim is mid-flight, so every verification-state write re-checks the name instead of trusting the row id."""
  if not resend_name:
    return False
  return (normalize_domain_name(resend_name) or resend_name.lower()) == row_domain.lower()


def map_resend_sending_status(status: str | None) -> CompanySendingDomainStatus:
  # temporary_failure: a verified domain failed a DNS re-check and Resend keeps it active while it retries (~72h). Keep
  # sending rather than flipping every invoice back to the platform sender on a DNS blip.
  if status in ("verified", "temporary_failure"):
    return "verified"
  if status in ("failed", "partially_failed"):
    return "failed"
  return "pending"


def is_sending_only_profile(capabilities: Mapping[str, Any] | None) -> bool:
  """Only domains this feature created (sending-only) may be touched in Resend: the platform's own sender domain and the
  inbox feature's receiving domains live in the same account."""
  return bool(capabilities) and capabilities.get("sending") == "enabled" and capabilities.get("receiving") != "enabled"  # type: ignore[union-attr]


def _can_send(domain: Mapping[str, Any]) -> bool:
  return (domain.get("capabilities") or {}).get("sending") == "enabled"


async def get_sending_domain(session: AsyncSession, company_id: UUID) -> Row | None:
  fetched = await repository.read_sending_domain(session, company_id)
  if fetched.error is not None:
    raise RuntimeError(f"Failed to load sending domain: {fetched.error['message']}")
  return fetched.first


async def _remove_created_resend_domain(resend_domain_id: str, company_id: UUID, domain: str) -> None:
  """Remove the Resend domain a claim created moments ago, after a later step of that claim failed (a 404 means it is
  already gone). When it cannot be removed it is orphaned in the shared account: an alert-flagged log names it for an
  operator to remove by hand."""
  failure: Any
  try:
    removed = await resend_request("DELETE", f"/domains/{resend_domain_id}")
    if not removed.error or _status_code(removed.error) == 404:
      return
    failure = removed.error
  except Exception as err:
    failure = err
  log.error(
    "sending-domain claim rollback could not remove the Resend domain it created; remove it by hand",
    {
      "operation": "sending-domain.claim.rollback",
      "companyId": str(company_id),
      "domain": domain,
      "resendDomainId": resend_domain_id,
      **_describe_provider_error(failure),
      "alert": True,
    },
  )


async def claim_sending_domain(session: AsyncSession, company_id: UUID, user_id: UUID, raw_domain: str) -> SendingDomainResult:
  """Claim a sending domain for the company: insert the row, register the domain in Resend with the sending capability,
  store the DNS records the user must publish. The insert goes first so the unique indexes serialize concurrent claims
  before we ever talk to Resend; every failure after that takes the row back."""
  domain = normalize_domain_name(raw_domain)
  if not domain:
    return SendingDomainRefused(400, "Ogiltig domän. Ange t.ex. dittbolag.se.")
  if blocked := validate_claimable_sending_domain(domain):
    return SendingDomainRefused(400, blocked)

  context: Row = {"operation": "sending-domain.claim", "companyId": str(company_id)}
  inserted = await repository.insert_sending_domain(session, company_id, user_id, domain)
  if inserted.error is not None:
    if inserted.error.get("code") == "23505":
      if "idx_company_sending_domains_company" in inserted.error["message"]:
        return SendingDomainRefused(409, "Bolaget har redan en avsändardomän. Ta bort den innan du lägger till en ny.")
      return SendingDomainRefused(409, "Domänen är redan registrerad.")
    log.error("sending-domain claim could not insert the row", {**context, "dbError": inserted.error["message"]})
    return SendingDomainRefused(500, "Kunde inte spara domänen. Försök igen om en stund.")
  row_id = inserted.rows[0]["id"]

  # Set once Resend has created the domain. From then on a rollback removes it too: left behind, it holds one of the
  # shared account's plan slots with no row pointing at it (crm#1288).
  resend_domain_id: str | None = None

  async def rollback() -> None:
    if resend_domain_id is not None:
      await _remove_created_resend_domain(resend_domain_id, company_id, domain)
    await repository.delete_sending_domain(session, company_id, user_id, row_id)

  try:
    # Sending only: receiving stays disabled, so the DNS list is DKIM/SPF only and the company's existing MX (their real
    # mailbox) is untouched.
    created = await resend_request(
      "POST", "/domains", json={"name": domain, "region": "eu-west-1", "capabilities": {"sending": "enabled", "receiving": "disabled"}}
    )
    if created.error or not created.data:
      await rollback()
      refusal = classify_domain_create_error(created.error)
      if refusal == "already_registered":
        return SendingDomainRefused(409, "Domänen finns redan hos e-postleverantören och kan inte läggas till automatiskt. Kontakta supporten.")
      if refusal == "plan_limit":
        # Every company's domain lives in the one platform account, so this refuses every claim until the plan grows or
        # domains are removed: the operators have to act, the customer cannot.
        return _provider_failure(
          SENDING_DOMAIN_CLAIM_PROVIDER_LIMIT,
          "sending-domain claim refused: the Resend account has used every domain its plan includes",
          {**context, "alert": True},
          created.error,
        )
      return _provider_failure(SENDING_DOMAIN_CLAIM_PROVIDER_ERROR, "sending-domain claim refused by Resend", context, created.error)
    resend_domain_id = str(created.data["id"])

    # A get rather than the create response: it has the full DNS record list and the per-record status the UI renders.
    fetched = await resend_request("GET", f"/domains/{resend_domain_id}")
    if fetched.error or not fetched.data:
      await rollback()
      return _provider_failure(
        SENDING_DOMAIN_CLAIM_PROVIDER_ERROR, "sending-domain claim could not read the DNS records of the domain it created", context, fetched.error
      )

    status = map_resend_sending_status(fetched.data["status"])
    now = datetime.now(UTC)
    updated = await repository.bind_resend_domain(
      session,
      company_id,
      row_id,
      domain,
      {
        "resend_domain_id": resend_domain_id,
        "dns_records": fetched.data.get("records"),
        "status": status,
        "verified_at": now if status == "verified" else None,
        "last_checked_at": now,
      },
    )
    if updated.error is not None:
      await rollback()
      log.error("sending-domain claim could not store the DNS records", {**context, "dbError": updated.error["message"]})
      return SendingDomainRefused(500, "Kunde inte spara domänen. Försök igen om en stund.")
    return SendingDomainDone(updated.rows[0])
  except Exception as err:
    # The domain Resend may already have created goes too, not only the row.
    await rollback()
    return _provider_failure(SENDING_DOMAIN_CLAIM_PROVIDER_ERROR, "sending-domain claim failed", context, err)


# Resend statuses with no DNS check running and none passed: the only ones a check should (re)start for. A pending check
# keeps running on Resend's side.
_NEEDS_VERIFICATION_RUN = ("not_started", "failed", "partially_failed")


async def check_sending_domain_verification(session: AsyncSession, company_id: UUID) -> SendingDomainResult:
  """Re-check verification with Resend and persist the outcome. Resend's state is read first: verify starts an
  asynchronous DNS check, and a get right after it reads that check as pending, so verifying on every check kept the
  stored status at pending even with correct DNS (crm#1044)."""
  row = await get_sending_domain(session, company_id)
  if row is None:
    return _NO_SENDING_DOMAIN
  if not row["resend_domain_id"]:
    return SendingDomainRefused(409, "Domänen saknar koppling till e-postleverantören. Ta bort den och lägg till den igen.")

  context: Row = {"operation": "sending-domain.verify", "companyId": str(company_id)}
  path = f"/domains/{row['resend_domain_id']}"
  try:
    fetched = await resend_request("GET", path)
    if fetched.data and fetched.data.get("status") in _NEEDS_VERIFICATION_RUN:
      await resend_request("POST", f"{path}/verify")
      fetched = await resend_request("GET", path)
    if fetched.error or not fetched.data:
      # 404: the domain was removed on Resend's side (by hand, to free a plan slot). Checking again never helps;
      # claiming it again does.
      if _status_code(fetched.error) == 404:
        return _provider_failure(SENDING_DOMAIN_VERIFY_PROVIDER_DOMAIN_MISSING, "sending-domain check: Resend no longer has the domain", context, fetched.error)
      return _provider_failure(SENDING_DOMAIN_VERIFY_PROVIDER_ERROR, "sending-domain check failed at Resend", context, fetched.error)

    # A domain without the sending capability can never carry outbound mail: fail loudly instead of ever flipping such a
    # row to verified.
    if not _can_send(fetched.data):
      return SendingDomainRefused(409, "Domänen är inte konfigurerad för utskick hos e-postleverantören. Ta bort den och lägg till den igen.")
    if not _resend_name_matches_row(fetched.data.get("name"), row["domain"]):
      return SendingDomainRefused(409, "Domänen stämmer inte med e-postleverantörens registrering. Ta bort den och lägg till den igen.")

    status = map_resend_sending_status(fetched.data["status"])
    now = datetime.now(UTC)
    updated = await repository.store_verification(
      session,
      company_id,
      row["id"],
      {
        "status": status,
        "dns_records": fetched.data.get("records"),
        "last_checked_at": now,
        "verified_at": row["verified_at"] or (now if status == "verified" else None),
      },
    )
    if updated.error is not None:
      log.error("sending-domain check could not store the status", {**context, "dbError": updated.error["message"]})
      return SendingDomainRefused(500, "Kunde inte spara status. Försök igen om en stund.")
    return SendingDomainDone(updated.rows[0])
  except Exception as err:
    return _provider_failure(SENDING_DOMAIN_VERIFY_PROVIDER_ERROR, "sending-domain check failed", context, err)


_NAME_UNSAFE = re.compile(r"[\r\n<>]")


async def update_sending_domain_settings(session: AsyncSession, company_id: UUID, user_id: UUID, patch: Mapping[str, Any]) -> SendingDomainResult:
  """Update the From address' local part, the display name (None clears it) or the enabled toggle. A key left out of the
  patch is left untouched."""
  row = await get_sending_domain(session, company_id)
  if row is None:
    return _NO_SENDING_DOMAIN

  values: Row = {}
  if "sender_local_part" in patch:
    local = normalize_sender_local_part(patch["sender_local_part"])
    if not local:
      return SendingDomainRefused(400, "Ogiltig avsändaradress. Använd små bokstäver, siffror, punkt, bindestreck eller understreck.")
    values["sender_local_part"] = local
  if "sender_name" in patch:
    name = patch["sender_name"]
    if name is not None:
      name = js_trim(_NAME_UNSAFE.sub("", name))
      if not 1 <= js_length(name) <= 120:
        return SendingDomainRefused(400, "Avsändarnamnet måste vara 1 till 120 tecken.")
    values["sender_name"] = name
  if "enabled" in patch:
    values["enabled"] = patch["enabled"]
  if not values:
    return SendingDomainDone(row)

  updated = await repository.update_sender_settings(session, company_id, user_id, row["id"], values)
  if updated.error is not None:
    return SendingDomainRefused(500, updated.error["message"])
  return SendingDomainDone(updated.rows[0])


async def remove_sending_domain(session: AsyncSession, company_id: UUID, user_id: UUID) -> SendingDomainResult:
  """Remove the sending domain: from Resend first, then the row. Only Resend domains this feature created (sending-only
  profile) are ever removed; anything else (a legacy row somehow bound to the platform sender or to an inbox domain)
  just drops the row and leaves Resend alone."""
  row = await get_sending_domain(session, company_id)
  if row is None:
    return _NO_SENDING_DOMAIN

  # Every refusal below keeps the row, so the customer can simply try again: dropping it while the Resend domain stays
  # would orphan a plan slot.
  context: Row = {"operation": "sending-domain.remove", "companyId": str(company_id)}
  if row["resend_domain_id"]:
    path = f"/domains/{row['resend_domain_id']}"
    try:
      fetched = await resend_request("GET", path)
      if fetched.error and _status_code(fetched.error) != 404:
        return _provider_failure(SENDING_DOMAIN_REMOVE_PROVIDER_ERROR, "sending-domain removal could not read the domain at Resend", context, fetched.error)
      if (
        fetched.data
        and is_sending_only_profile(fetched.data.get("capabilities"))
        and not validate_claimable_sending_domain(normalize_domain_name(fetched.data["name"]) or fetched.data["name"])
      ):
        removed = await resend_request("DELETE", path)
        if removed.error and _status_code(removed.error) != 404:
          return _provider_failure(SENDING_DOMAIN_REMOVE_PROVIDER_ERROR, "sending-domain removal refused by Resend", context, removed.error)
    except Exception as err:
      return _provider_failure(SENDING_DOMAIN_REMOVE_PROVIDER_ERROR, "sending-domain removal failed", context, err)

  deleted = await repository.delete_sending_domain(session, company_id, user_id, row["id"])
  if deleted.error is not None:
    log.error("sending-domain removal could not delete the row", {**context, "dbError": deleted.error["message"]})
    return SendingDomainRefused(500, "Kunde inte ta bort domänen. Försök igen om en stund.")
  return SendingDomainDone({"removed": True})


type WebhookApplyOutcome = Literal["applied", "no_match", "error"]
"""`error` is answered with a 500 so Resend (Svix) retries; `no_match` with a 200, because the event belongs to a domain
this table does not track (platform sender, inbox domains) and retrying would never change that."""


async def _sending_confirmed(resend_domain_id: str, domain: str) -> bool:
  """Resend says the domain can send and is still the domain the row claims."""
  try:
    fetched = await resend_request("GET", f"/domains/{resend_domain_id}")
    return not fetched.error and bool(fetched.data) and _can_send(fetched.data) and _resend_name_matches_row(fetched.data.get("name"), domain)
  except Exception:
    return False


async def apply_sending_domain_status_from_webhook(session: AsyncSession, event: Mapping[str, Any]) -> WebhookApplyOutcome:
  """Apply a Resend `domain.updated` event (`{ id, status, records? }`) so verification flips without the user pressing
  "Kontrollera igen". The event's status has no capability breakdown, so before a row flips to verified the sending
  capability is confirmed with Resend; when that fails the stored status is kept (the manual check remains)."""
  found = await repository.read_by_resend_domain(session, event.get("id"))
  if found.error is not None:
    return "error"
  if (row := found.first) is None:
    return "no_match"

  status = map_resend_sending_status(event.get("status"))
  now = datetime.now(UTC)
  values: Row = {"last_checked_at": now}
  # An event without records leaves the stored ones.
  if "records" in event:
    values["dns_records"] = event["records"]
  if status != "verified":
    values["status"] = status
  elif await _sending_confirmed(event["id"], row["domain"]):
    values |= {"status": status, "verified_at": row["verified_at"] or now}

  updated = await repository.store_verification(session, row["company_id"], row["id"], values)
  return "applied" if updated.error is None else "error"
