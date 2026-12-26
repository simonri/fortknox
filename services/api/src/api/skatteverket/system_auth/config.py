"""Configuration of the system auth flow (system-auth/config.ts).

Unlike the personal BankID flow, it authenticates the platform itself with an organisation certificate (OAuth2 Client
Credentials): one token for every tenant and no user session. A company authorizes it once by granting the platform's org
number the behörigheter in OMBUD_ROLES (ombud_client.py).

Modes: 'off' (default) never uses it; 'shadow' only records and logs which companies have a verified grant; 'on' makes
background reads prefer it for companies with a verified grant, with user tokens as the fallback."""

import base64
import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from cryptography import x509
from cryptography.x509.oid import NameOID

from api.settings import settings

type SystemAuthMode = Literal["off", "shadow", "on"]
type SystemAuthMechanism = Literal["mtls", "private_key_jwt", "stub"]


def get_system_auth_mode() -> SystemAuthMode:
  raw = settings.SKATTEVERKET_SYSTEM_AUTH_MODE.lower()
  return raw if raw in ("on", "shadow") else "off"  # type: ignore[return-value]


def get_system_auth_mechanism() -> SystemAuthMechanism:
  raw = settings.SKATTEVERKET_SYSTEM_AUTH_MECHANISM.lower()
  return raw if raw in ("private_key_jwt", "stub") else "mtls"  # type: ignore[return-value]


def get_system_token_url() -> str | None:
  return settings.SKATTEVERKET_SYSTEM_OAUTH_TOKEN_URL or None


def get_system_client_id() -> str | None:
  return settings.SKATTEVERKET_SYSTEM_CLIENT_ID or None


def get_system_client_secret() -> str | None:
  """Sent only when set: an application registered with "valfritt certifikat" authenticates with id and secret, one with
  "utpekat certifikat" with its id and the named certificate."""
  return settings.SKATTEVERKET_SYSTEM_CLIENT_SECRET or None


def get_system_scopes() -> list[str]:
  """Exactly the APIs the ombud path calls: ska (skattekonto), momsdeklaration, obr (Ombudshantering). No AGI scope: AGI
  kvittens reads always run on a member's own token."""
  return re.split(r"\s+", settings.SKATTEVERKET_SYSTEM_SCOPES.strip()) if settings.SKATTEVERKET_SYSTEM_SCOPES.strip() else ["ska", "momsdeklaration", "obr"]


def get_system_api_gw_credentials() -> tuple[str, str] | None:
  """The system application's own gateway keys (id, secret). Both or neither: a lone one falls back to the shared pair
  rather than mixing two applications."""
  client_id, client_secret = settings.SKATTEVERKET_SYSTEM_APIGW_CLIENT_ID, settings.SKATTEVERKET_SYSTEM_APIGW_CLIENT_SECRET
  return (client_id, client_secret) if client_id and client_secret else None


def get_ombud_org_number() -> str | None:
  """The platform's own org number: what a company grants the behörighet to."""
  return settings.SKATTEVERKET_OMBUD_ORG_NUMBER or None


def _decode_pem(raw: str) -> str | None:
  """PEM settings arrive base64-wrapped: many environment UIs mangle raw newlines."""
  if not raw:
    return None
  try:
    decoded = base64.b64decode(raw).decode()
  except ValueError:
    return None
  return decoded if "-----BEGIN" in decoded else None


def get_system_cert_pem() -> str | None:
  return _decode_pem(settings.SKATTEVERKET_SYSTEM_CERT_PEM_B64)


def get_system_key_pem() -> str | None:
  return _decode_pem(settings.SKATTEVERKET_SYSTEM_KEY_PEM_B64)


def get_system_key_passphrase() -> str | None:
  return settings.SKATTEVERKET_SYSTEM_KEY_PASSPHRASE or None


def get_system_ca_pem() -> str | None:
  return _decode_pem(settings.SKATTEVERKET_SYSTEM_CA_PEM_B64)


def is_system_auth_configured() -> bool:
  """Whether the system flow can mint tokens. The stub mechanism (tests, local development) needs no certificate."""
  if get_system_auth_mode() == "off":
    return False
  if get_system_auth_mechanism() == "stub":
    return True
  return bool(get_system_token_url() and get_system_cert_pem() and get_system_key_pem())


@dataclass(frozen=True, slots=True)
class SystemCertInfo:
  subject: str
  not_after: str
  days_until_expiry: int
  expires_soon: bool


CERT_EXPIRY_WARNING_DAYS = 30

# OpenSSL's short names, which Node prints, for the attributes cryptography names otherwise or by a dotted OID.
_OPENSSL_NAMES = {
  NameOID.STREET_ADDRESS: "street",
  NameOID.ORGANIZATION_IDENTIFIER: "organizationIdentifier",
  NameOID.SERIAL_NUMBER: "serialNumber",
  NameOID.SURNAME: "SN",
  NameOID.GIVEN_NAME: "GN",
  NameOID.TITLE: "title",
  NameOID.INITIALS: "initials",
  NameOID.GENERATION_QUALIFIER: "generationQualifier",
  NameOID.X500_UNIQUE_IDENTIFIER: "x500UniqueIdentifier",
  NameOID.DN_QUALIFIER: "dnQualifier",
  NameOID.PSEUDONYM: "pseudonym",
  NameOID.EMAIL_ADDRESS: "emailAddress",
  NameOID.JURISDICTION_COUNTRY_NAME: "jurisdictionC",
  NameOID.JURISDICTION_LOCALITY_NAME: "jurisdictionL",
  NameOID.JURISDICTION_STATE_OR_PROVINCE_NAME: "jurisdictionST",
  NameOID.BUSINESS_CATEGORY: "businessCategory",
  NameOID.POSTAL_ADDRESS: "postalAddress",
  NameOID.POSTAL_CODE: "postalCode",
  NameOID.INN: "INN",
  NameOID.OGRN: "OGRN",
  NameOID.SNILS: "SNILS",
  NameOID.UNSTRUCTURED_NAME: "unstructuredName",
}


def _node_subject(name: x509.Name) -> str:
  """Node's X509Certificate.subject: one RDN per line in the certificate's order, a multi-valued one joined by ' + '."""
  return "\n".join(" + ".join(attribute.rfc4514_string(_OPENSSL_NAMES) for attribute in rdn) for rdn in name.rdns)


def get_system_cert_info(now: datetime | None = None) -> SystemCertInfo | None:
  """The configured certificate's expiry for the status endpoint; None when there is none or it cannot be parsed."""
  pem = get_system_cert_pem()
  if not pem:
    return None
  try:
    cert = x509.load_pem_x509_certificate(pem.encode())
  except ValueError:
    return None
  not_after = cert.not_valid_after_utc
  days = math.floor((not_after - (now or datetime.now(UTC))).total_seconds() / 86400)
  return SystemCertInfo(_node_subject(cert.subject), f"{not_after:%Y-%m-%dT%H:%M:%S}.000Z", days, days <= CERT_EXPIRY_WARNING_DAYS)
