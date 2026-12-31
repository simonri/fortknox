"""Billo (port of src/lib/digital-mailboxes/billo.ts): the Partner and Mailbox APIs (creating a company's Billo business mailbox and
reading it) and the Sender API with SendEasy (sending as the company). Partner and Mailbox are marked Draft by Billo.

Two credentials:
  - the partner API key: exchanged at POST /partner/v1/auth/token (x-api-key) for a JWT that reaches the Partner and Mailbox APIs;
  - the sender OAuth client: client credentials at the identity server, a token for the Sender API and SendEasy.

Receiving: Fortknox is one partner customer at Billo, and the API key is bound to it (the token's partner_customer_id claim). Each
company's mailbox is enrolled under it as an end customer (enrollmentId); the key cannot register customers of its own. Billo shows
only documents that arrive after the enrolment. A company holds no BankID, so the mandate is NotRequired: the company's consent, given
by its admin in Fortknox, is recorded on our side (digital_mailbox_connections)."""

import base64
from datetime import datetime
from typing import Any, Literal

from api.auth.dates import js_date_parse
from api.common.abort import AbortSignal
from api.common.js_error import error_message, js_slice, js_str
from api.common.js_json import json_parse
from api.common.js_regex import js_re
from api.common.safe_fetch import safe_fetch
from api.common.zod import js_trim
from api.mailer.community_templates import encode_uri_component
from api.money import format_amount_input
from api.notifications.digital_mailboxes.http import (
  DIGITAL_MAILBOX_TIMEOUT_MS,
  DigitalMailboxApiError,
  IssuedToken,
  ProviderResponse,
  TokenCache,
  provider_request,
  to_base64,
  token_lifetime,
  with_token,
)
from api.notifications.digital_mailboxes.identifiers import swedish_vat_number
from api.settings import settings

_PROVIDER: Literal["billo"] = "billo"
_NON_DIGIT = js_re(r"\D")

# SendEasy lives on the partner gateway, not on the Sender API host its spec names (Billo, 2026-10-22, for the sandbox; production is
# taken to follow the same gateway).
BILLO_HOSTS: dict[str, dict[str, str]] = {
  "sandbox": {
    "partner": "https://sandbox-api.billo.life/partner",
    "mailbox": "https://sandbox-api.billo.life/partner/mailbox",
    "sender": "https://sandbox-sender-api.billo.life",
    "sendeasy": "https://sandbox-api.billo.life/sendeasy",
    "identity": "https://sandbox-identity.billo.life/connect/token",
  },
  "production": {
    "partner": "https://api.billo.life/partner",
    "mailbox": "https://api.billo.life/partner/mailbox",
    "sender": "https://sender-api.billo.life",
    "sendeasy": "https://api.billo.life/sendeasy",
    "identity": "https://identity.billo.life/connect/token",
  },
}

# Billo answers 409 with this errorCode when the company's mailbox is already enrolled (by us or another partner).
BILLO_ALREADY_ENROLLED = "13"

# The webhook events the Inkorg acts on.
BILLO_WEBHOOK_EVENTS = ("PartnerDocumentReceived",)

# Pages of 100 the sync reads at most per run: newest first, so new documents are on the first page.
_MAX_DOCUMENT_PAGES = 5
_DOCUMENT_PAGE_SIZE = 100

_KINDS = {"INVOICE": "invoice", "RECEIPT": "receipt", "LETTER": "letter"}

# SendEasy statuses that mean the document did not go out.
_SENDEASY_FAILED = frozenset({"Error", "MissingFile", "MissingDetails"})


def read_billo_config_from_env() -> dict[str, Any] | None:
  """The deployment's Billo configuration (`{environment, hosts, partnerApiKey, sender: {clientId, clientSecret} | None,
  webhookSecret}`), or None when it holds no Billo credential. The environment is sandbox unless it says production."""
  environment = "production" if js_trim(settings.BILLO_ENVIRONMENT) == "production" else "sandbox"
  partner_api_key = js_trim(settings.BILLO_PARTNER_API_KEY) or None
  client_id, client_secret = js_trim(settings.BILLO_SENDER_CLIENT_ID), js_trim(settings.BILLO_SENDER_CLIENT_SECRET)
  sender = {"clientId": client_id, "clientSecret": client_secret} if client_id and client_secret else None
  if not partner_api_key and not sender:
    return None
  return {
    "environment": environment,
    "hosts": BILLO_HOSTS[environment],
    "partnerApiKey": partner_api_key,
    "sender": sender,
    "webhookSecret": js_trim(settings.BILLO_WEBHOOK_SECRET) or None,
  }


def _text(value: Any) -> str | None:
  return value if isinstance(value, str) else None


def _trimmed(value: Any) -> str | None:
  return (js_trim(value) or None) if isinstance(value, str) else None


def _bearer(token: str) -> dict[str, str]:
  return {"authorization": f"Bearer {token}"}


def billo_partner_customer_id(token: str) -> str | None:
  """The partner customer a partner token is bound to (its partner_customer_id claim), or None."""
  parts = token.split(".")
  try:
    payload = parts[1] if len(parts) > 1 else ""
    claims = json_parse(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
  except ValueError:
    return None
  return _trimmed(claims.get("partner_customer_id")) if isinstance(claims, dict) else None


class BilloMailboxClient:
  """The company's own mailbox. An account is `{accountRef: partnerCustomerId, mailboxRef: enrollmentId}`."""

  def __init__(self, hosts: dict[str, str], api_key: str) -> None:
    self._hosts = hosts

    async def issue() -> IssuedToken:
      answer = await provider_request(
        _PROVIDER, method="POST", url=f"{hosts['partner']}/v1/auth/token", headers={"x-api-key": api_key}, description="partner token"
      )
      token = _text(answer.fields.get("accessToken"))
      if not token:
        raise DigitalMailboxApiError(_PROVIDER, "auth", "token answer carried no accessToken")
      return IssuedToken(token, token_lifetime(answer.fields.get("expiresIn")))

    self._tokens = TokenCache(issue)

  async def _call(self, method: Literal["GET", "POST", "DELETE"], url: str, description: str, json: Any = None) -> ProviderResponse:
    return await with_token(
      self._tokens, lambda token: provider_request(_PROVIDER, method=method, url=url, headers=_bearer(token), json=json, description=description)
    )

  async def _partner_customer_id(self) -> str:
    """Fortknox's partner customer, which the API key is bound to."""

    async def named_by(token: str) -> str | None:
      return billo_partner_customer_id(token)

    partner_customer_id = await with_token(self._tokens, named_by)
    if not partner_customer_id:
      raise DigitalMailboxApiError(_PROVIDER, "auth", "the partner token names no partner customer")
    return partner_customer_id

  def _client_url(self, partner_customer_id: str) -> str:
    return f"{self._hosts['mailbox']}/v1/clients/{encode_uri_component(partner_customer_id)}"

  async def create_business_mailbox(self, company: dict[str, Any]) -> dict[str, Any]:
    """Enrol the company's own mailbox (`{orgNumber, companyName, addressLine1, postalCode, city, representative: {name, personnummer,
    email, phone}}`) as an end customer under Fortknox's partner customer: `{partnerCustomerId, enrollmentId, status, customerNumber,
    billoAddress}`. Safe to repeat: an enrolment that already exists under it is looked up instead."""
    partner_customer_id = await self._partner_customer_id()
    representative = company["representative"]
    try:
      enrolled = await self._call(
        "POST",
        f"{self._client_url(partner_customer_id)}/enrollments/business",
        "enrol business mailbox",
        {
          "customer": {
            "orgNumber": company["orgNumber"],
            "companyName": company["companyName"],
            "addressLine1": company["addressLine1"],
            "postalCode": company["postalCode"],
            "city": company["city"],
            "representativeName": representative["name"],
            "representativeSsn": representative["personnummer"],
            "representativeEmail": representative["email"],
            "representativePhone": representative["phone"],
          },
          # A company cannot sign with BankID; its consent is recorded in Fortknox.
          "forordnande": {"signingMethod": "NotRequired"},
        },
      )
    except DigitalMailboxApiError as err:
      if err.kind == "conflict" and err.provider_code == BILLO_ALREADY_ENROLLED:
        # Ours from an earlier attempt, or another partner's: only our own enrolment list can tell, and Billo deliberately says no more.
        existing = await self._find_enrollment(partner_customer_id, company["orgNumber"])
        if existing:
          return existing
      raise
    enrollment_id = _text(enrolled.fields.get("enrollmentId"))
    if not enrollment_id:
      raise DigitalMailboxApiError(_PROVIDER, "unavailable", "enrolment answered no enrollmentId")
    return self._enrolment(partner_customer_id, enrollment_id, enrolled.fields)

  @staticmethod
  def _enrolment(partner_customer_id: str, enrollment_id: str, fields: dict[str, Any]) -> dict[str, Any]:
    return {
      "partnerCustomerId": partner_customer_id,
      "enrollmentId": enrollment_id,
      "status": _text(fields.get("status")),
      "customerNumber": _text(fields.get("customerNumber")),
      "billoAddress": fields.get("billoAddress"),
    }

  async def _find_enrollment(self, partner_customer_id: str, org_number: str) -> dict[str, Any] | None:
    answer = await self._call("GET", f"{self._client_url(partner_customer_id)}/enrollments?page=1&pageSize=100", "list enrolments")

    def org_digits(item: dict[str, Any]) -> str:
      number = item.get("orgNumber")
      return "" if number is None else _NON_DIGIT.sub("", js_str(number))

    hit = next((item for item in answer.fields.get("items") or [] if org_digits(item).endswith(org_number)), None)
    if hit is None:
      return None
    found = hit.get("enrollmentId") if hit.get("enrollmentId") is not None else hit.get("id")
    enrollment_id = "" if found is None else js_str(found)
    return self._enrolment(partner_customer_id, enrollment_id, hit) if enrollment_id else None

  async def disconnect(self, account: dict[str, str | None]) -> None:
    """End the enrolment: Billo stops delivering and the mailbox is free to enrol again."""
    if not account["mailboxRef"]:
      return
    url = f"{self._client_url(str(account['accountRef']))}/enrollments/{encode_uri_component(account['mailboxRef'])}"
    try:
      await self._call("DELETE", url, "disconnect enrolment")
    except DigitalMailboxApiError as err:
      # Already gone at Billo: the disconnect has happened.
      if err.kind != "not_found":
        raise

  async def register_webhook(self, callback_url: str, secret: str) -> dict[str, str | None]:
    """Register (or replace) the webhook on Fortknox's partner customer, which fires for every company enrolled under it: `{id}`. The
    partner-wide endpoint refuses a key bound to a partner customer."""
    url = f"{self._client_url(await self._partner_customer_id())}/webhook"
    body = {"callbackUrl": callback_url, "secret": secret, "eventTypes": list(BILLO_WEBHOOK_EVENTS)}
    answer = await self._call("POST", url, "register webhook", body)
    return {"id": _text(answer.fields.get("id"))}

  def _documents_url(self, account: dict[str, str | None]) -> str:
    if not account["mailboxRef"]:
      raise DigitalMailboxApiError(_PROVIDER, "rejected", "the Billo connection has no enrolment")
    return f"{self._client_url(str(account['accountRef']))}/enrollments/{encode_uri_component(account['mailboxRef'])}/documents"

  async def list_documents(self, account: dict[str, str | None], since: datetime | None) -> list[dict[str, str | None]]:
    """The documents published to the mailbox at or after `since` (all of them when None), newest first: `{ref, receivedAt}`."""
    base = self._documents_url(account)
    since_ms = since.timestamp() * 1000 if since else None
    listed: list[dict[str, str | None]] = []
    for page in range(1, _MAX_DOCUMENT_PAGES + 1):
      answer = await self._call("GET", f"{base}?page={page}&pageSize={_DOCUMENT_PAGE_SIZE}", "document listing")
      reached_older = False
      for item in answer.fields.get("items") or []:
        published_at = item.get("publishedAt")
        if not item.get("id") or not published_at:
          continue  # not yet published to the mailbox
        published_ms = js_date_parse(published_at)
        if since_ms is not None and published_ms is not None and published_ms < since_ms:
          reached_older = True
          continue
        listed.append({"ref": item["id"], "receivedAt": published_at})
      # Newest first: a page that reaches before `since` is the last one needed.
      if reached_older or not answer.fields.get("hasNextPage"):
        break
    return listed

  async def get_document(self, account: dict[str, str | None], ref: str) -> dict[str, Any]:
    """One document with what Billo says about it and its file: `{document: {ref, receivedAt, subject, senderName, senderOrgNumber,
    kind, meta}, files: [{name, contentType, bytes}]}`."""
    base = f"{self._documents_url(account)}/{encode_uri_component(ref)}"
    detail = (await self._call("GET", base, "document detail")).fields
    download = (await self._call("GET", f"{base}/download", "document download url")).fields
    if not download.get("downloadUrl"):
      raise DigitalMailboxApiError(_PROVIDER, "unavailable", "download answered no downloadUrl")

    # A signed object-storage URL from Billo's answer: fetched without our token and through the public-address guard, never following
    # redirects.
    try:
      response = await safe_fetch(download["downloadUrl"], {"method": "GET", "signal": AbortSignal.timeout(DIGITAL_MAILBOX_TIMEOUT_MS)})
    except Exception as err:
      raise DigitalMailboxApiError(_PROVIDER, "network", f"document file: {error_message(err)}") from err
    if not response.is_success:
      kind: Literal["unavailable", "rejected"] = "unavailable" if response.status_code >= 500 else "rejected"
      raise DigitalMailboxApiError(_PROVIDER, kind, f"document file answered {response.status_code}", response.status_code)
    content = await response.aread()

    invoice_data = detail.get("invoiceData")
    biller_name = _text(invoice_data.get("billerName")) if isinstance(invoice_data, dict) else None
    received_at = detail.get("publishedAt") if detail.get("publishedAt") is not None else detail.get("created")
    return {
      "document": {
        "ref": ref,
        "receivedAt": received_at,
        "subject": detail.get("title"),
        "senderName": biller_name if biller_name is not None else _trimmed(detail.get("sender")),
        "senderOrgNumber": None,
        "kind": _KINDS.get((detail.get("type") or "").upper(), "other"),
        "meta": {"type": detail.get("type"), "invoice_data": invoice_data},
      },
      "files": [
        {
          "name": _trimmed(download.get("fileName")) or f"billo-{ref}.pdf",
          "contentType": (download.get("contentType") or "application/pdf").lower(),
          "bytes": content,
        }
      ],
    }


def parse_billo_webhook(event_type: str | None, payload: str) -> dict[str, Any]:
  """A Billo callback as `{eventType, documentId, enrollmentId, partnerCustomerId}`. The event name is in X-Billo-Event-Type; the body
  comes in two shapes, camelCase from the Mailbox service (with the enrolment) and an older snake_case one with the document only.
  Raises DigitalMailboxApiError when the body is not JSON."""
  try:
    parsed = json_parse(payload)
  except ValueError as err:
    raise DigitalMailboxApiError(_PROVIDER, "rejected", "webhook body is not JSON") from err
  body: dict[str, Any] = parsed if isinstance(parsed, dict) else {}
  return {
    "eventType": _trimmed(event_type) or "unknown",
    "documentId": _trimmed(body.get("documentId")) or _trimmed(body.get("document_id")),
    "enrollmentId": _trimmed(body.get("endCustomerId")),
    "partnerCustomerId": _trimmed(body.get("clientId")),
  }


class BilloSenderClient:
  """The company as a sender. A recipient is `{kind: 'company', orgNumber}` or `{kind: 'person', personnummer}`."""

  payslip_reaches_non_users = True
  payslip_needs_employer_contact = False

  def __init__(self, hosts: dict[str, str], client: dict[str, str]) -> None:
    self._hosts = hosts

    async def issue() -> IssuedToken:
      form = {"grant_type": "client_credentials", "client_id": client["clientId"], "client_secret": client["clientSecret"]}
      answer = await provider_request(_PROVIDER, method="POST", url=hosts["identity"], form=form, description="sender token")
      token = _text(answer.fields.get("access_token"))
      if not token:
        raise DigitalMailboxApiError(_PROVIDER, "auth", "token answer carried no access_token")
      return IssuedToken(token, token_lifetime(answer.fields.get("expires_in")))

    self._tokens = TokenCache(issue)

  async def _post(self, path: str, json: Any, description: str, base: str | None = None) -> ProviderResponse:
    url = f"{base or self._hosts['sender']}{path}"
    return await with_token(
      self._tokens, lambda token: provider_request(_PROVIDER, method="POST", url=url, headers=_bearer(token), json=json, description=description)
    )

  async def register_sender(self, company: dict[str, str]) -> dict[str, str]:
    """Register the company (`{orgNumber, name}`) as a tenant: `{status: 'active', tenantRef}`."""
    vat = swedish_vat_number(company["orgNumber"])
    if not vat:
      raise DigitalMailboxApiError(_PROVIDER, "rejected", "company organisationsnummer is not valid")
    name = company["name"]
    answer = await self._post("/v1/tenant", {"name": name, "company_id": [{"name": name, "orgnr": vat}]}, "tenant registration")
    tenant_ref = _trimmed(answer.headers.get("billo-objkey"))
    if not tenant_ref:
      raise DigitalMailboxApiError(_PROVIDER, "unavailable", "tenant registration answered no billo-objkey")
    # The token's scope names the tenants it may send for: ask for a new one.
    self._tokens.invalidate()
    return {"status": "active", "tenantRef": tenant_ref}

  async def is_reachable(self, tenant_ref: str, recipient: dict[str, str]) -> bool:
    key = encode_uri_component(tenant_ref)
    if recipient["kind"] == "person":
      personnummer = recipient["personnummer"]
      matched = (await self._post(f"/v1/tenant/{key}/usermatch", {"ssns": [personnummer]}, "user match")).fields.get("ssns")
      return isinstance(matched, list) and personnummer in matched
    vat = swedish_vat_number(recipient["orgNumber"])
    if not vat:
      return False
    matched = (await self._post(f"/v1/tenant/{key}/companymatch/vatnr", {"list": [vat]}, "company match")).fields.get("list")
    return isinstance(matched, list) and vat in matched

  async def send_invoice(self, tenant_ref: str, recipient: dict[str, str], invoice: dict[str, Any]) -> dict[str, str | None]:
    """Send an invoice (`{subject, generatedAt, invoiceNumber, pdf: {name, bytes}, payment}`): `{providerRef}`. Without a payment
    (no Swedish giro to pay to) it goes as a document."""
    if recipient["kind"] == "person":
      target = {"ssn": recipient["personnummer"]}
    else:
      vat = swedish_vat_number(recipient["orgNumber"])
      if not vat:
        raise DigitalMailboxApiError(_PROVIDER, "rejected", "recipient organisationsnummer is not valid")
      target = {"vat": vat}
    payment, pdf = invoice["payment"], invoice["pdf"]
    body: dict[str, Any] = {
      **target,
      "subject": invoice["subject"],
      "generated_at": invoice["generatedAt"],
      "type": "invoice" if payment else "letter",
      "retain": False,
      "files": [{"name": pdf["name"], "content_type": "application/pdf", "data": to_base64(pdf["bytes"])}],
    }
    if payment:
      body["context"] = {
        "invoice": {
          "payment": {
            "payable": True,
            "currency": "SEK",
            "due_date": payment["dueDate"],
            "total_owed": format_amount_input(payment["amount"], "."),
            "type": "SE_OCR" if payment["referenceType"] == "ocr" else "TENANT_REF",
            "method": "1" if payment["method"] == "bankgiro" else "2",
            "account": payment["account"],
            "reference": js_slice(payment["reference"], 25),
          },
          "invoice_reference": invoice["invoiceNumber"],
        }
      }
    answer = await self._post(f"/v1/tenant/{encode_uri_component(tenant_ref)}/content", body, "send content")
    return {"providerRef": _trimmed(answer.headers.get("billo-objkey"))}

  async def send_payslip(self, tenant_ref: str, personnummer: str, payslip: dict[str, Any]) -> dict[str, str | None]:
    """Through SendEasy: a Billo user gets it in the mailbox, anyone else a BankID or Freja protected link by email or SMS, so every
    employee is reached. SendEasy takes the same sender token (its spec names no auth; the sandbox accepts the token)."""
    answer = await self._post(
      "/v1/Send",
      {
        "documentType": "Payslip",
        "fileName": payslip["pdf"]["name"],
        "fileContent": to_base64(payslip["pdf"]["bytes"]),
        "tenantKey": tenant_ref,
        "receiver": {
          "ssn": personnummer,
          "firstName": payslip["firstName"],
          "lastName": payslip["lastName"],
          "email": payslip["email"],
          "phoneNumber": payslip["phone"],
        },
      },
      "SendEasy send",
      self._hosts["sendeasy"],
    )
    status = _text(answer.fields.get("status"))
    if status in _SENDEASY_FAILED:
      raise DigitalMailboxApiError(_PROVIDER, "rejected", f"SendEasy answered status {status}", None, status)
    document_id = answer.fields.get("documentId")
    return {"providerRef": _text(document_id if document_id is not None else answer.fields.get("id"))}


def create_billo_provider(config: dict[str, Any]) -> dict[str, Any]:
  """The provider as get_digital_mailbox_providers answers it: `{id, config, receiver, sender}`, each direction None without its
  credentials."""
  return {
    "id": _PROVIDER,
    "config": config,
    "receiver": BilloMailboxClient(config["hosts"], config["partnerApiKey"]) if config["partnerApiKey"] else None,
    "sender": BilloSenderClient(config["hosts"], config["sender"]) if config["sender"] else None,
  }
