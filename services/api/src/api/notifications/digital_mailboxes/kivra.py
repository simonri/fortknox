"""Kivra (port of src/lib/digital-mailboxes/kivra.ts): the Partner API (reading a company's Kivra Företag inbox) and the Tenant API
(sending as the company).

Both APIs live on one host per environment and authenticate with OAuth 2.0 client credentials at POST /v1/auth (HTTP Basic). Kivra
issues the Partner API its own client, so the two keep separate token caches; a deployment that holds only one of them gets only that
direction.

Receiving is pull: a company activates Fortknox as its partner in Kivra (Kivra then knows the company by its company_key), and the sync
lists the company's inbox and downloads each new content's file parts. Nothing is marked handled at Kivra: those labels are the
company's own, and what Fortknox already filed is known from the arrivals."""

import base64
import hashlib
import hmac
import json
import re
import time
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import Any, Literal

from api.auth.dates import js_date_parse
from api.common.js_error import js_slice
from api.common.js_json import js_stringify, js_to_number, json_parse
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.mailer.community_templates import encode_uri_component
from api.money import format_amount_input
from api.notifications.digital_mailboxes.http import (
  DigitalMailboxApiError,
  DigitalMailboxErrorKind,
  IssuedToken,
  ProviderResponse,
  TokenCache,
  provider_download,
  provider_request,
  to_base64,
  token_lifetime,
  with_token,
)
from api.notifications.digital_mailboxes.identifiers import org_number_from_vat_number, payslip_employer_contact, swedish_vat_number
from api.settings import settings

_PROVIDER: Literal["kivra"] = "kivra"

KIVRA_BASE_URLS = {"sandbox": "https://sender.sandbox-api.kivra.com", "production": "https://sender.api.kivra.com"}

# File parts the Inkorg can file. Text and HTML letters have no file to archive.
_FILABLE_PART_TYPES = frozenset({"application/pdf", "image/jpeg", "image/png"})

# Kivra refuses a content body over 1 MB, base64 included. Checked before sending, so the person reads why instead of a bare 413.
KIVRA_MAX_CONTENT_BYTES = 1_000_000

# The provider_code on the conflict register_sender raises when the company is a sender through another service and Kivra would not take
# the access request: trying again does not help, so it is not reported as a failure to retry.
KIVRA_SENDER_ELSEWHERE = "sender_elsewhere"

# Refusals that say nothing about the request itself: the provider was down, slow or busy.
_TRANSIENT_KINDS: frozenset[DigitalMailboxErrorKind] = frozenset({"network", "unavailable", "rate_limited"})

# How old a partner webhook delivery may be before it is refused as a replay.
_WEBHOOK_TOLERANCE_SECONDS = 300
_WEBHOOK_EVENTS = ("integration.created", "integration.deleted", "content.created")

_HTTPS = js_re(r"^https:\/\/", re.IGNORECASE)
_REGION = re.compile(r"[A-Z]{2}|[0-9]{3}")
_SIGNATURE_SEPARATOR = js_re(r"[,\s]+")
_SIGNATURE = re.compile(r"v1=([0-9a-f]+)", re.IGNORECASE | re.ASCII)


def _credentials(client_id: str, client_secret: str) -> dict[str, str] | None:
  client_id, client_secret = js_trim(client_id), js_trim(client_secret)
  return {"clientId": client_id, "clientSecret": client_secret} if client_id and client_secret else None


def read_kivra_config_from_env() -> dict[str, Any] | None:
  """The deployment's Kivra configuration (`{environment, baseUrl, partner, tenant, webhookSecret, onboardingUrl}`, a client being
  `{clientId, clientSecret}`), or None when it holds no Kivra client at all. The environment is sandbox unless it says production, so a
  stray client id never reaches production by omission. The onboarding link is Kivra's partner-only flow, so it lives in the settings,
  not in the code; without it the deployment does not receive from Kivra."""
  environment = "production" if js_trim(settings.KIVRA_ENVIRONMENT) == "production" else "sandbox"
  tenant = _credentials(settings.KIVRA_CLIENT_ID, settings.KIVRA_CLIENT_SECRET)
  partner = _credentials(settings.KIVRA_PARTNER_CLIENT_ID, settings.KIVRA_PARTNER_CLIENT_SECRET)
  if not tenant and not partner:
    return None
  onboarding = js_trim(settings.KIVRA_ONBOARDING_URL)
  return {
    "environment": environment,
    "baseUrl": KIVRA_BASE_URLS[environment],
    "partner": partner,
    "tenant": tenant,
    "webhookSecret": js_trim(settings.KIVRA_WEBHOOK_SECRET) or None,
    "onboardingUrl": onboarding if _HTTPS.search(onboarding) else None,
  }


def _token_cache_for(base_url: str, client: dict[str, str]) -> TokenCache:
  async def issue() -> IssuedToken:
    basic = base64.b64encode(f"{client['clientId']}:{client['clientSecret']}".encode()).decode("ascii")
    answer = await provider_request(
      _PROVIDER,
      method="POST",
      url=f"{base_url}/v1/auth",
      headers={"authorization": f"Basic {basic}"},
      form={"grant_type": "client_credentials"},
      description="token",
    )
    token = answer.fields.get("access_token")
    if not isinstance(token, str) or not token:
      raise DigitalMailboxApiError(_PROVIDER, "auth", "token answer carried no access_token")
    return IssuedToken(token, token_lifetime(answer.fields.get("expires_in")))

  return TokenCache(issue)


def _bearer(token: str) -> dict[str, str]:
  return {"authorization": f"Bearer {token}"}


def _objects(value: Any) -> list[dict[str, Any]]:
  return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _object(value: Any) -> dict[str, Any]:
  return value if isinstance(value, dict) else {}


def _received_at(content: dict[str, Any]) -> str | None:
  received_at = content.get("received_at")
  return received_at if received_at is not None else content.get("created_at")


class KivraPartnerClient:
  """The company's own inbox. An account is `{accountRef: company_key, mailboxRef: None}`."""

  def __init__(self, base_url: str, client: dict[str, str]) -> None:
    self._base_url = base_url
    self._tokens = _token_cache_for(base_url, client)

  async def _get(self, url: str, description: str) -> ProviderResponse:
    return await with_token(self._tokens, lambda token: provider_request(_PROVIDER, method="GET", url=url, headers=_bearer(token), description=description))

  def _content_url(self, account: dict[str, str | None]) -> str:
    return f"{self._base_url}/v3/partner/company/{encode_uri_component(str(account['accountRef']))}/content"

  async def find_company_key(self, org_number: str) -> str | None:
    """The company_key of a company that has activated Fortknox, found by its organisationsnummer."""
    vat = swedish_vat_number(org_number)
    if not vat:
      return None
    answer = await self._get(f"{self._base_url}/v3/partner/company?vat_number={encode_uri_component(vat)}", "company lookup")
    return next((c["key"] for c in _objects(answer.json) if isinstance(c.get("key"), str) and c.get("vat_number", vat) == vat), None)

  async def list_documents(self, account: dict[str, str | None], since: datetime | None) -> list[dict[str, str | None]]:
    """The contents received at or after `since` (all of them when None): `{ref, receivedAt}`."""
    answer = await self._get(self._content_url(account), "inbox listing")
    since_ms = since.timestamp() * 1000 if since else None

    def wanted(received_at: str | None) -> bool:
      if since_ms is None or received_at is None:
        return True
      received_ms = js_date_parse(received_at)
      return received_ms is not None and received_ms >= since_ms

    return [
      {"ref": item["key"], "receivedAt": _received_at(item)}
      for item in _objects(answer.json)
      # What the company threw away in Kivra is not underlag it wants filed.
      if isinstance(item.get("key"), str) and item["key"] and _object(item.get("labels")).get("trashed") is not True and wanted(_received_at(item))
    ]

  async def get_document(self, account: dict[str, str | None], ref: str) -> dict[str, Any]:
    """One content with what Kivra says about it and its file parts, in Kivra's order: `{document: {ref, receivedAt, subject,
    senderName, senderOrgNumber, kind, meta}, files: [{name, contentType, bytes}]}`."""
    base = f"{self._content_url(account)}/{encode_uri_component(ref)}"
    meta = (await self._get(base, "content metadata")).fields
    parts = _objects(meta.get("parts"))
    labels = _object(meta.get("labels"))
    sender_org_numbers = (org_number_from_vat_number(vat) for vat in meta.get("sender_vat_numbers") or [])
    files = [file for index, part in enumerate(parts, start=1) if (file := await self._download_part(base, ref, index, part)) is not None]
    return {
      "document": {
        "ref": ref,
        "receivedAt": _received_at(meta),
        "subject": meta.get("subject"),
        "senderName": meta.get("sender_name"),
        "senderOrgNumber": next((number for number in sender_org_numbers if number is not None), None),
        "kind": "invoice" if meta.get("type") == "invoice" else "other",
        "meta": {
          **{key: meta.get(key) for key in ("type", "origin", "transaction_at", "sender_vat_numbers")},
          "reminder": labels.get("reminder"),
          "governmental": labels.get("governmental"),
          **{key: meta.get(key) for key in ("payment_options", "references", "accounting")},
          "parts": [{key: part.get(key) for key in ("name", "content_type", "size")} for part in parts],
        },
      },
      "files": files,
    }

  async def _download_part(self, content_url: str, ref: str, index: int, part: dict[str, Any]) -> dict[str, Any] | None:
    """The part's file, checked against Kivra's sha256; None for a part that is not a file to archive. Parts count from 1."""
    content_type = (part.get("content_type") or "").lower()
    if content_type not in _FILABLE_PART_TYPES:
      return None
    content, _ = await with_token(
      self._tokens, lambda token: provider_download(_PROVIDER, f"{content_url}?part={index}", _bearer(token), f"content part {index}")
    )
    if part.get("sha256") and hashlib.sha256(content).hexdigest() != part["sha256"].lower():
      raise DigitalMailboxApiError(_PROVIDER, "rejected", f"content part {index} failed its sha256 check")
    extension = "pdf" if content_type == "application/pdf" else content_type.split("/")[1]
    return {"name": js_trim(part.get("name") or "") or f"kivra-{ref}-{index}.{extension}", "contentType": content_type, "bytes": content}


def _pdf_part(pdf: dict[str, Any]) -> dict[str, str]:
  return {"name": pdf["name"], "content_type": "application/pdf", "data": to_base64(pdf["bytes"])}


def _sek(amount: Any) -> dict[str, str]:
  return {"monetary_amount": format_amount_input(amount, "."), "currency": "SEK"}


@cache
def _region_names() -> dict[str, str]:
  """Intl.DisplayNames(['en'], {type: 'region'}), recorded from Node by docs/port/tools/parity/record_channels_region_names.mjs."""
  return json.loads((Path(__file__).parent / "region_names_en.json").read_text(encoding="utf-8"))


def _country_name(code: str | None) -> str:
  """Kivra's country field is a name (its example: "Sweden"); company_settings holds ISO codes."""
  trimmed = js_trim(code or "")
  iso = trimmed.upper() or "SE"
  return _region_names().get(iso, iso) if _REGION.fullmatch(iso) else trimmed


def kivra_salaryslip(statement: dict[str, Any], created_at: datetime) -> dict[str, Any]:
  """The `salaryslip` object a Kivra payslip requires (schema se.kivra.com/schemas/json/salaryslip/v1.0): the employer with its contact
  details, the pay period and its gross, tax and net, and the year to date. Every object in the schema refuses unknown fields, so
  nothing else goes in."""
  employer = statement["employer"]
  vat = swedish_vat_number(employer["orgNumber"])
  ten = org_number_from_vat_number(vat)
  if not vat or not ten:
    raise DigitalMailboxApiError(_PROVIDER, "rejected", "employer organisationsnummer is not valid")
  contact = payslip_employer_contact(employer)
  if not contact:
    raise DigitalMailboxApiError(_PROVIDER, "rejected", "the employer address, email or phone is missing", None, "employer_contact_missing")
  return {
    "document_metadata": {"creation_timestamp": created_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), "source_system": "Fortknox"},
    "employment": {
      "employer": {
        "legal_name": employer["name"],
        "legal_identifiers": {"vat_number": vat, "org_number": f"{ten[:6]}-{ten[6:]}"},
        "contact_information": {
          "address": {
            "street_address": contact["streetAddress"],
            "postal_code": contact["postalCode"],
            "city": contact["city"],
            "country": _country_name(employer.get("country")),
          },
          "email_address": contact["email"],
          "telephone_number": contact["phone"],
        },
      }
    },
    "yearly_accumulated_gross_pay": _sek(statement["yearToDateGrossPay"]),
    "yearly_accumulated_taxes": _sek(statement["yearToDateTax"]),
    "pay_period": {
      "start_date": statement["periodStart"],
      "end_date": statement["periodEnd"],
      "payout_date": statement["payoutDate"],
      "gross_pay": _sek(statement["grossPay"]),
      "tax_deducted": _sek(statement["taxDeducted"]),
      "net_pay": _sek(statement["netPay"]),
    },
  }


def _object_key(answer: ProviderResponse) -> str | None:
  return js_trim(answer.headers.get("kivra-objkey") or "") or None


class KivraTenantClient:
  """The company as a sender. A recipient is `{kind: 'company', orgNumber}` or `{kind: 'person', personnummer}`."""

  payslip_reaches_non_users = False
  payslip_needs_employer_contact = True

  def __init__(self, base_url: str, client: dict[str, str]) -> None:
    self._base_url = base_url
    self._tokens = _token_cache_for(base_url, client)

  async def _call(self, method: Literal["GET", "POST"], path: str, description: str, json: Any = None) -> ProviderResponse:
    url = f"{self._base_url}/v2/tenant{path}"
    return await with_token(
      self._tokens, lambda token: provider_request(_PROVIDER, method=method, url=url, headers=_bearer(token), json=json, description=description)
    )

  async def register_sender(self, company: dict[str, str]) -> dict[str, str]:
    """Register the company (`{orgNumber, name}`) as a tenant: `{status: 'active', tenantRef}`. Kivra answers 409 when the
    organisationsnummer is already a tenant outside this client's scope (the company sends through another service). Retrying never
    changes that: access to the existing tenant is asked for instead, Kivra approves or rejects it, and check_sender_request follows it
    up (`{status: 'pending' | 'rejected', requestRef}`)."""
    vat = swedish_vat_number(company["orgNumber"])
    if not vat:
      raise DigitalMailboxApiError(_PROVIDER, "rejected", "company organisationsnummer is not valid")
    name = company["name"]
    try:
      answer = await self._call("POST", "", "tenant registration", {"name": name, "company_id": [{"name": name, "orgnr": vat}]})
    except DigitalMailboxApiError as err:
      if err.kind != "conflict":
        raise
      return await self._request_access(vat)
    tenant_ref = _object_key(answer)
    if not tenant_ref:
      raise DigitalMailboxApiError(_PROVIDER, "unavailable", "tenant registration answered no kivra-objkey")
    # The new tenant joins the client's scope only in a token issued after it.
    self._tokens.invalidate()
    return {"status": "active", "tenantRef": tenant_ref}

  async def _request_access(self, vat: str) -> dict[str, str]:
    """Ask Kivra for access to the tenant that already holds the organisationsnummer."""
    try:
      answer = await self._call("POST", "/request_access", "tenant access request", {"vat_number": vat})
    except DigitalMailboxApiError as err:
      # A provider that is down or slow is worth trying again; any other refusal leaves the conflict standing.
      if err.kind in _TRANSIENT_KINDS:
        raise
      raise DigitalMailboxApiError(_PROVIDER, "conflict", str(err), err.status, KIVRA_SENDER_ELSEWHERE) from err
    request_ref = _object_key(answer)
    if not request_ref:
      raise DigitalMailboxApiError(_PROVIDER, "unavailable", "tenant access request answered no kivra-objkey")
    # The request's own status scope comes with a token issued after it.
    self._tokens.invalidate()
    return self._access_request_outcome(answer.fields, request_ref)

  async def check_sender_request(self, request_ref: str) -> dict[str, str]:
    """Where an access request register_sender left pending stands now."""
    answer = await self._call("GET", f"/request_access/{encode_uri_component(request_ref)}", "tenant access request status")
    return self._access_request_outcome(answer.fields, request_ref)

  def _access_request_outcome(self, request: dict[str, Any], request_ref: str) -> dict[str, str]:
    """Kivra's request object: accepted carries the tenant to send as, which joins the scope only in a new token."""
    status, tenant_key = (js_trim(value) if isinstance(value := request.get(key), str) else "" for key in ("status", "tenant_key"))
    if status.lower() == "accepted" and tenant_key:
      self._tokens.invalidate()
      return {"status": "active", "tenantRef": tenant_key}
    return {"status": "rejected" if status.lower() == "rejected" else "pending", "requestRef": request_ref}

  async def is_reachable(self, tenant_ref: str, recipient: dict[str, str]) -> bool:
    """Whether the recipient has a mailbox this sender may deliver to."""
    if recipient["kind"] == "person":
      return await self._matches(tenant_ref, "usermatch/ssn", recipient["personnummer"], "user match")
    return await self.has_company_mailbox(tenant_ref, recipient["orgNumber"])

  async def has_company_mailbox(self, tenant_ref: str, org_number: str | None) -> bool:
    """Whether Kivra lists the organisationsnummer (sent as its Swedish VAT number) as a company with a mailbox."""
    return await self._matches(tenant_ref, "companymatch/vatnr", swedish_vat_number(org_number), "company match")

  async def _matches(self, tenant_ref: str, path: str, value: str | None, description: str) -> bool:
    if not value:
      return False
    matched = (await self._call("POST", f"/{encode_uri_component(tenant_ref)}/{path}", description, {"list": [value]})).fields.get("list")
    return isinstance(matched, list) and value in matched

  async def send_invoice(self, tenant_ref: str, recipient: dict[str, str], invoice: dict[str, Any]) -> dict[str, str | None]:
    """Send an invoice (`{subject, generatedAt, invoiceNumber, pdf: {name, bytes}, payment}`): `{providerRef}`."""
    person = recipient["kind"] == "person"
    if person:
      target = {"ssn": recipient["personnummer"]}
    else:
      vat = swedish_vat_number(recipient["orgNumber"])
      if not vat:
        raise DigitalMailboxApiError(_PROVIDER, "rejected", "recipient organisationsnummer is not valid")
      target = {"vat_number": vat}
    payment = invoice["payment"]
    body: dict[str, Any] = {
      **target,
      "subject": invoice["subject"],
      "generated_at": invoice["generatedAt"],
      # An invoice needs a payment block; one with no Swedish giro to pay to goes as a letter, the PDF itself carrying how to pay.
      "type": "invoice" if payment else "letter",
      "parts": [_pdf_part(invoice["pdf"])],
    }
    if payment:
      body["payment_multiple_options"] = {
        # Payable in Kivra for a person; a company pays from its own bank (Kivra's own example for a company recipient is not payable).
        "payable": person,
        "currency": "SEK",
        "method": "1" if payment["method"] == "bankgiro" else "2",
        "account": payment["account"],
        "options": [
          {
            "due_date": payment["dueDate"],
            "amount": format_amount_input(payment["amount"], "."),
            "type": "SE_OCR" if payment["referenceType"] == "ocr" else "TENANT_REF",
            "reference": js_slice(payment["reference"], 25),
          }
        ],
      }
    return await self._post_content(tenant_ref, body)

  async def send_payslip(self, tenant_ref: str, personnummer: str, payslip: dict[str, Any]) -> dict[str, str | None]:
    return await self._post_content(
      tenant_ref,
      {
        "ssn": personnummer,
        "subject": payslip["subject"],
        "generated_at": payslip["generatedAt"],
        # letter.salary is deprecated since 2026-10-01; salaryslip carries the figures as data, and the PDF stays the payslip itself.
        "type": "salaryslip",
        "salaryslip": kivra_salaryslip(payslip["statement"], datetime.now(UTC)),
        "parts": [_pdf_part(payslip["pdf"])],
      },
    )

  async def _post_content(self, tenant_ref: str, body: dict[str, Any]) -> dict[str, str | None]:
    size = len(js_stringify(body).encode("utf-8", "replace"))
    if size > KIVRA_MAX_CONTENT_BYTES:
      message = f"content is {size} bytes, Kivra takes at most {KIVRA_MAX_CONTENT_BYTES}"
      raise DigitalMailboxApiError(_PROVIDER, "rejected", message, 413, "too_large")
    answer = await self._call("POST", f"/{encode_uri_component(tenant_ref)}/content", "send content", body)
    return {"providerRef": _object_key(answer)}


def verify_kivra_webhook_signature(*, secret: str, payload: str, timestamp: str | None, signatures: list[str], now_ms: float | None = None) -> bool:
  """X-KIVRA-TIMESTAMP and one or more X-KIVRA-SIGNATURE: v1=<hex HMAC-SHA256 of "<timestamp>:<raw body>"> (several during a secret
  rotation; any match is enough). `signatures` is every header value; a joined header ("v1=a, v1=b") is split too. Never raises."""
  if not secret or not timestamp or not signatures:
    return False
  sent_at = js_to_number(timestamp)
  now = (time.time() * 1000 if now_ms is None else now_ms) / 1000
  # NaN and infinities fail the comparison.
  if not abs(now - sent_at) <= _WEBHOOK_TOLERANCE_SECONDS:
    return False
  expected = hmac.new(secret.encode(), f"{timestamp}:{payload}".encode("utf-8", "replace"), hashlib.sha256).hexdigest()
  matches = (_SIGNATURE.fullmatch(candidate) for header in signatures for candidate in _SIGNATURE_SEPARATOR.split(header))
  return any(hmac.compare_digest(match.group(1).lower(), expected) for match in matches if match)


def parse_kivra_webhook(payload: str) -> dict[str, Any] | None:
  """The partner webhook body as `{id, type, companyKey, vatNumber, contentKey}`, or None for an event type this integration does not
  act on. Raises DigitalMailboxApiError when the body is not JSON or lacks its id or company_key."""
  try:
    parsed = json_parse(payload)
  except ValueError as err:
    raise DigitalMailboxApiError(_PROVIDER, "rejected", "webhook body is not JSON") from err
  body = _object(parsed)
  event_type, event_id, data = body.get("event_type"), body.get("id"), _object(body.get("data"))
  if event_type not in _WEBHOOK_EVENTS:
    return None
  company_key = data.get("company_key")
  if not isinstance(event_id, str) or not isinstance(company_key, str) or not company_key:
    raise DigitalMailboxApiError(_PROVIDER, "rejected", "webhook body lacks id or company_key")
  vat_number, content_key = (value if isinstance(value := data.get(key), str) else None for key in ("vat_number", "content_key"))
  return {"id": event_id, "type": event_type, "companyKey": company_key, "vatNumber": vat_number, "contentKey": content_key}


def create_kivra_provider(config: dict[str, Any]) -> dict[str, Any]:
  """The provider as get_digital_mailbox_providers answers it: `{id, config, receiver, sender}`. Receiving needs the onboarding link as
  well as the client: without it no company could be brought to activate Fortknox."""
  receives = config["partner"] and config["onboardingUrl"]
  return {
    "id": _PROVIDER,
    "config": config,
    "receiver": KivraPartnerClient(config["baseUrl"], config["partner"]) if receives else None,
    "sender": KivraTenantClient(config["baseUrl"], config["tenant"]) if config["tenant"] else None,
  }
