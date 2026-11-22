"""A company's own inbound mail domain for the invoice inbox (port of
src/extensions/general/invoice-inbox/lib/custom-domains.ts, ported early by purchasing.api.02 for the
/extensions/ext/invoice-inbox/inbox/domain routes and the inbound webhook; its test file stays purchasing.api.03's).

The domain is registered in our Resend account with the receiving capability only; DNS verification is the ownership
gate. Only receiving-only domains this feature created are ever adopted, verified or deleted, because the same Resend
account holds the platform's outbound sending domains. An adopted orphan never inherits 'verified'. The routes are
off unless INBOX_CUSTOM_DOMAINS_ENABLED (product decision 2026-07-02).

Each supabase call of the TS was its own statement: here each runs in a savepoint, and a refused write answers the
error the way PostgREST did.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import idna
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.common.js_error import error_message
from api.common.js_json import js_stringify, to_js_value
from api.documents import repository
from api.settings import settings
from api.supplier_invoices import resend_inbound


@dataclass(frozen=True, slots=True)
class CustomDomainResult:
  """`{ ok: true, data }` or `{ ok: false, status, error }`."""

  ok: bool
  data: Any = None
  status: int = 200
  error: str | None = None


def _fail(status: int, error: str) -> CustomDomainResult:
  return CustomDomainResult(ok=False, status=status, error=error)


# Public mailbox providers a company can never own: fail fast instead of a claim that can never verify.
PUBLIC_EMAIL_DOMAINS = frozenset(
  {
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "hotmail.se", "live.com", "live.se", "msn.com",
    "icloud.com", "me.com", "mac.com", "yahoo.com", "ymail.com", "protonmail.com", "proton.me", "fastmail.com",
    "gmx.com", "telia.com", "comhem.se", "spray.se", "passagen.se",
  }
)  # fmt: skip

_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*://")
_EDGE_DOTS = re.compile(r"^\.+|\.+$")
_LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\Z")
_HAS_LETTER = re.compile(r"[a-z]")


def _domain_to_ascii(value: str) -> str:
  """node:url domainToASCII: the punycoded hostname, '' when the input is not a valid domain."""
  try:
    return idna.encode(value, uts46=True, transitional=False).decode("ascii")
  except (idna.IDNAError, UnicodeError):
    return ""


def normalize_inbound_domain(raw: str) -> str | None:
  """What users paste ("Faktura.Hansbolag.SE.", a full URL, an email address) as a lowercased, punycoded hostname,
  or None when no valid hostname can be extracted."""
  value = str(raw if raw is not None else "").strip().lower()
  value = _SCHEME.sub("", value, count=1)
  value = value.split("/")[0].split("?")[0]
  at = value.rfind("@")
  if at != -1:
    value = value[at + 1 :]
  value = _EDGE_DOTS.sub("", value)
  if not value:
    return None
  ascii_ = _domain_to_ascii(value)
  if not ascii_:
    return None
  return ascii_ if _is_valid_hostname(ascii_) else None


def _is_valid_hostname(domain: str) -> bool:
  if len(domain) < 4 or len(domain) > 253:
    return False
  labels = domain.split(".")
  if len(labels) < 2:
    return False
  if not all(_LABEL.match(label) for label in labels):
    return False
  # The TLD must contain a letter: rejects IP addresses and all-numeric TLDs.
  return bool(_HAS_LETTER.search(labels[-1]))


def validate_claimable_domain(domain: str) -> str | None:
  """A Swedish refusal when the domain must not be claimed (public mailbox providers, the shared inbound domain and
  its subdomains, the app's own host), else None."""
  if domain in PUBLIC_EMAIL_DOMAINS:
    return "Publika e-postdomäner (t.ex. Gmail, Outlook) kan inte användas. Ange en domän som bolaget äger."
  reserved: list[str] = []
  shared = settings.MAIL_INBOUND_DOMAIN.lower()
  if shared:
    reserved.append(shared)
  try:
    app_host = (urlsplit(settings.FRONTEND_BASE_URL).hostname or "").lower()
    if app_host:
      reserved.append(app_host)
  except ValueError:
    pass
  for r in reserved:
    if domain == r or domain.endswith(f".{r}"):
      return "Den här domänen är reserverad och kan inte användas som egen domän."
  return None


def map_resend_domain_status(status: str) -> str:
  """temporary_failure (a verified domain failing a DNS re-check while Resend retries) keeps routing."""
  if status in ("verified", "temporary_failure"):
    return "verified"
  if status == "failed":
    return "failed"
  return "pending"


def resolve_claimed_domain_status(was_adopted: bool, resend_status: str) -> str:
  """An adopted orphan never inherits 'verified': the new claimant re-proves DNS control first."""
  return "pending" if was_adopted else map_resend_domain_status(resend_status)


def is_receiving_only_profile(capabilities: Mapping[str, Any] | None) -> bool:
  return bool(capabilities) and capabilities.get("receiving") == "enabled" and capabilities.get("sending") == "disabled"  # type: ignore[union-attr]


def _jsonb(value: Any) -> str | None:
  return None if value is None else js_stringify(to_js_value(value))


def _now_iso() -> str:
  return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def get_custom_domain(session: AsyncSession, company_id: UUID | str) -> dict[str, Any] | None:
  fetched = await repository.fetch(session, "SELECT * FROM company_inbound_domains WHERE company_id = CAST(:c AS uuid)", {"c": str(company_id)})
  if fetched.error is not None:
    raise RuntimeError(f"Failed to load custom domain: {fetched.error.get('message')}")
  return pg_row(fetched.first) if fetched.first is not None else None


async def _find_existing_resend_domain(domain: str) -> dict[str, Any] | None:
  """An orphan a crashed claim left in our Resend account, to adopt instead of dead-ending the user."""
  after: str | None = None
  for _ in range(10):
    listed = await resend_inbound.resend_request("GET", "/domains", params={"limit": 100, **({"after": after} if after else {})})
    if listed.error is not None or not listed.data:
      return None
    rows = listed.data.get("data") or []
    hit = next((d for d in rows if (normalize_inbound_domain(d["name"]) or d["name"].lower()) == domain), None)
    if hit is not None:
      return hit
    if not listed.data.get("has_more") or not rows:
      return None
    after = rows[-1]["id"]
  return None


async def claim_custom_domain(session: AsyncSession, company_id: UUID | str, raw_domain: str) -> CustomDomainResult:
  """Insert the row (its unique indexes serialize concurrent claims), register the domain in Resend with the
  receiving capability, and store the DNS records the user must publish."""
  domain = normalize_inbound_domain(raw_domain)
  if not domain:
    return _fail(400, "Ogiltig domän. Ange t.ex. faktura.dittbolag.se.")
  blocked = validate_claimable_domain(domain)
  if blocked:
    return _fail(400, blocked)

  inserted = await repository.fetch(
    session,
    "INSERT INTO company_inbound_domains (company_id, domain, status) VALUES (CAST(:c AS uuid), :d, 'pending') RETURNING *",
    {"c": str(company_id), "d": domain},
  )
  if inserted.error is not None or inserted.first is None:
    if inserted.error is not None and inserted.error.get("code") == "23505":
      message = (
        "Bolaget har redan en egen domän. Ta bort den innan du lägger till en ny."
        if "idx_company_inbound_domains_company" in str(inserted.error.get("message"))
        else "Domänen är redan registrerad."
      )
      return _fail(409, message)
    return _fail(500, (inserted.error or {}).get("message") or "Kunde inte spara domänen.")
  row_id = str(inserted.first["id"])

  async def rollback() -> None:
    await repository.fetch(
      session, "DELETE FROM company_inbound_domains WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)", {"id": row_id, "c": str(company_id)}
    )

  try:
    # Receiving only: we never send from the customer's domain.
    created = await resend_inbound.resend_request(
      "POST", "/domains", json={"name": domain, "region": "eu-west-1", "capabilities": {"receiving": "enabled", "sending": "disabled"}}
    )
    was_adopted = False
    if created.error is not None or not created.data:
      adopted = await _find_existing_resend_domain(domain)
      if adopted is None:
        await rollback()
        return _fail(502, f"Kunde inte registrera domänen hos e-postleverantören: {(created.error or {}).get('message') or 'okänt fel'}")
      # Never adopt a domain this feature didn't create (the platform's own outbound sending domains).
      if not is_receiving_only_profile(adopted.get("capabilities")):
        await rollback()
        return _fail(409, "Domänen används redan för e-postutskick i plattformen och kan inte användas som inkorgsdomän. Använd en underdomän i stället.")
      resend_domain_id = adopted["id"]
      was_adopted = True
    else:
      resend_domain_id = created.data["id"]

    fetched = await resend_inbound.resend_request("GET", f"/domains/{resend_domain_id}")
    if fetched.error is not None or not fetched.data:
      await rollback()
      return _fail(502, f"Kunde inte hämta DNS-poster: {(fetched.error or {}).get('message') or 'okänt fel'}")

    status = resolve_claimed_domain_status(was_adopted, fetched.data.get("status"))
    now = _now_iso()
    updated = await repository.fetch(
      session,
      """
        UPDATE company_inbound_domains
           SET resend_domain_id = :rid, dns_records = CAST(:records AS jsonb), status = :s, verified_at = CAST(CAST(:verified AS text) AS timestamptz),
               last_checked_at = CAST(CAST(:now AS text) AS timestamptz)
         WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)
        RETURNING *
      """,
      {
        "rid": resend_domain_id,
        "records": _jsonb(fetched.data.get("records")),
        "s": status,
        "verified": now if status == "verified" else None,
        "now": now,
        "id": row_id,
        "c": str(company_id),
      },
    )
    if updated.error is not None or updated.first is None:
      await rollback()
      return _fail(500, (updated.error or {}).get("message") or "Kunde inte spara DNS-poster.")
    return CustomDomainResult(ok=True, data=pg_row(updated.first))
  except Exception as err:
    await rollback()
    return _fail(502, error_message(err) or "Domänregistreringen misslyckades.")


async def check_custom_domain_verification(session: AsyncSession, company_id: UUID | str) -> CustomDomainResult:
  """verify() starts Resend's DNS check; get() reads the (possibly updated) status and the per-record state."""
  row = await get_custom_domain(session, company_id)
  if row is None:
    return _fail(404, "Ingen egen domän är registrerad.")
  if not row.get("resend_domain_id"):
    return _fail(409, "Domänen saknar koppling till e-postleverantören. Ta bort den och lägg till den igen.")

  try:
    await resend_inbound.resend_request("POST", f"/domains/{row['resend_domain_id']}/verify")
    fetched = await resend_inbound.resend_request("GET", f"/domains/{row['resend_domain_id']}")
    if fetched.error is not None or not fetched.data:
      return _fail(502, f"Kunde inte kontrollera domänen: {(fetched.error or {}).get('message') or 'okänt fel'}")
    # Without the receiving capability Resend's 'verified' only reflects sending records: never flip such a row.
    if ((fetched.data.get("capabilities") or {}).get("receiving")) != "enabled":
      return _fail(409, "Domänen är inte konfigurerad för mottagning hos e-postleverantören. Ta bort den och använd en underdomän i stället.")

    status = map_resend_domain_status(fetched.data.get("status"))
    now = _now_iso()
    verified_at = (row.get("verified_at") or now) if status == "verified" else row.get("verified_at")
    updated = await repository.fetch(
      session,
      """
        UPDATE company_inbound_domains
           SET status = :s, dns_records = CAST(:records AS jsonb), last_checked_at = CAST(CAST(:now AS text) AS timestamptz),
               verified_at = CAST(CAST(:verified AS text) AS timestamptz)
         WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)
        RETURNING *
      """,
      {"s": status, "records": _jsonb(fetched.data.get("records")), "now": now, "verified": verified_at, "id": row["id"], "c": str(company_id)},
    )
    if updated.error is not None or updated.first is None:
      return _fail(500, (updated.error or {}).get("message") or "Kunde inte spara status.")
    return CustomDomainResult(ok=True, data=pg_row(updated.first))
  except Exception as err:
    return _fail(502, error_message(err) or "Kontrollen misslyckades.")


async def remove_custom_domain(session: AsyncSession, company_id: UUID | str) -> CustomDomainResult:
  """Delete the domain from Resend first, then the row: deleting the row while a verified domain lingers in Resend
  would let a later claim adopt a domain whose MX still receives someone else's mail."""
  row = await get_custom_domain(session, company_id)
  if row is None:
    return _fail(404, "Ingen egen domän är registrerad.")

  if row.get("resend_domain_id"):
    try:
      # Only receiving-only domains this feature created are removed; a legacy row bound to anything else just drops.
      fetched = await resend_inbound.resend_request("GET", f"/domains/{row['resend_domain_id']}")
      if fetched.error is not None and fetched.error.get("statusCode") != 404:
        return _fail(502, f"Kunde inte kontrollera domänen hos e-postleverantören: {fetched.error.get('message')}")
      if fetched.data and is_receiving_only_profile(fetched.data.get("capabilities")):
        removed = await resend_inbound.resend_request("DELETE", f"/domains/{row['resend_domain_id']}")
        if removed.error is not None and removed.error.get("statusCode") != 404:
          return _fail(502, f"Kunde inte ta bort domänen hos e-postleverantören: {removed.error.get('message')}")
    except Exception as err:
      return _fail(502, error_message(err) or "Borttagningen misslyckades.")

  deleted = await repository.fetch(
    session, "DELETE FROM company_inbound_domains WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)", {"id": row["id"], "c": str(company_id)}
  )
  if deleted.error is not None:
    return _fail(500, str(deleted.error.get("message")))
  return CustomDomainResult(ok=True, data={"removed": True})


async def find_company_for_recipient_domains(session: AsyncSession, recipient_domains: list[str]) -> dict[str, str] | None:
  """The owning company of the first verified recipient domain, in recipient order. Catch-all by design: any local
  part on a verified domain routes to the company (Resend has accepted the message; there is no bounce path)."""
  unique = list(dict.fromkeys(d.lower() for d in recipient_domains))
  if not unique:
    return None
  fetched = await repository.fetch(
    session, "SELECT company_id, domain FROM company_inbound_domains WHERE domain = ANY(CAST(:ds AS text[])) AND status = 'verified'", {"ds": unique}
  )
  if fetched.error is not None or not fetched.rows:
    return None
  by_domain = {str(r["domain"]).lower(): r for r in fetched.rows}
  for d in unique:
    hit = by_domain.get(d)
    if hit is not None:
      return {"companyId": str(hit["company_id"]), "domain": hit["domain"]}
  return None


async def apply_domain_status_from_webhook(session: AsyncSession, event: Mapping[str, Any]) -> bool:
  """A Resend `domain.updated` event, so verification flips without "Kontrollera igen". The event's 'verified' carries
  no capability breakdown: receiving is confirmed with Resend before a row ever flips to verified (fail closed)."""
  found = (await repository.fetch(session, "SELECT id, verified_at FROM company_inbound_domains WHERE resend_domain_id = :rid", {"rid": event.get("id")})).first
  if found is None:
    return False
  row = pg_row(found)
  status = map_resend_domain_status(str(event.get("status")))
  has_records = "records" in event
  now = _now_iso()

  if status == "verified":
    receiving_confirmed = False
    try:
      fetched = await resend_inbound.resend_request("GET", f"/domains/{event.get('id')}")
      receiving_confirmed = fetched.error is None and ((fetched.data or {}).get("capabilities") or {}).get("receiving") == "enabled"
    except Exception:
      receiving_confirmed = False
    if not receiving_confirmed:
      sets = "last_checked_at = CAST(CAST(:now AS text) AS timestamptz)" + (", dns_records = CAST(:records AS jsonb)" if has_records else "")
      kept = await repository.fetch(
        session,
        f"UPDATE company_inbound_domains SET {sets} WHERE id = CAST(:id AS uuid)",
        {"now": now, "records": _jsonb(event.get("records")), "id": row["id"]},
      )
      return kept.error is None

  verified_at = (row.get("verified_at") or now) if status == "verified" else row.get("verified_at")
  sets = "status = :s, last_checked_at = CAST(CAST(:now AS text) AS timestamptz), verified_at = CAST(CAST(:verified AS text) AS timestamptz)"
  if has_records:
    sets += ", dns_records = CAST(:records AS jsonb)"
  updated = await repository.fetch(
    session,
    f"UPDATE company_inbound_domains SET {sets} WHERE id = CAST(:id AS uuid)",
    {"s": status, "now": now, "verified": verified_at, "records": _jsonb(event.get("records")), "id": row["id"]},
  )
  return updated.error is None


async def is_company_admin(session: AsyncSession, user_id: UUID | str, company_id: UUID | str) -> bool:
  """The route's owner/admin check (company_members.role)."""
  role = (
    await session.execute(
      text("SELECT role FROM company_members WHERE company_id = CAST(:c AS uuid) AND user_id = CAST(:u AS uuid)"), {"c": str(company_id), "u": str(user_id)}
    )
  ).scalar_one_or_none()
  return role in ("owner", "admin")
