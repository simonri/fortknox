"""Token transports of the system (Client Credentials) flow (system-auth/transport.ts).

Skatteverket's org flow ("CCG sysorg") is mTLS at the token endpoint: the org certificate on the handshake, the client in
the form. The RFC 7523 private_key_jwt variant stays behind the same seam, and the stub exists for tests and local
development without certificate material."""

import base64
import json
import os
import ssl
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import urlencode

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from api.common import fetch as fetch_module
from api.common.abort import AbortSignal
from api.common.js_json import json_parse
from api.common.require_https import require_https_url
from api.skatteverket.system_auth import config

_TIMEOUT_MS = 15_000


@dataclass(frozen=True, slots=True)
class SystemTokenResult:
  access_token: str
  # Epoch milliseconds.
  expires_at: int


class SystemAuthTransport(Protocol):
  async def fetch_token(self, scopes: list[str]) -> SystemTokenResult: ...


class SystemTransportError(Exception):
  name = "SystemTransportError"


def _parse_token_response(status: int, body: str) -> SystemTokenResult:
  if not 200 <= status < 300:
    raise SystemTransportError(f"Skatteverket token endpoint svarade med {status}: {body[:200]}")
  try:
    parsed = json_parse(body)
  except (ValueError, RecursionError) as e:
    raise SystemTransportError("Skatteverket token endpoint returnerade ogiltig JSON.") from e
  token = parsed.get("access_token") if isinstance(parsed, dict) else None
  if not token:
    raise SystemTransportError("Skatteverket token endpoint returnerade ingen access_token.")
  expires_in = parsed.get("expires_in")
  seconds = expires_in if isinstance(expires_in, int | float) and not isinstance(expires_in, bool) else 3600
  return SystemTokenResult(token, int(time.time() * 1000 + seconds * 1000))


def _client_ssl_context(cert: str, key: str, passphrase: str | None, ca: str | None) -> ssl.SSLContext:
  context = ssl.create_default_context(cadata=ca)
  # load_cert_chain reads files only: a private (0600) one, gone as soon as it is read.
  fd, name = tempfile.mkstemp(suffix=".pem")
  try:
    with os.fdopen(fd, "w") as file:
      file.write(f"{cert.rstrip()}\n{key.rstrip()}\n")
    # An encrypted key without a passphrase raises instead of prompting on a terminal.
    context.load_cert_chain(name, password=passphrase or "")
  finally:
    Path(name).unlink()
  return context


class MtlsTransport:
  async def fetch_token(self, scopes: list[str]) -> SystemTokenResult:
    token_url, cert, key = config.get_system_token_url(), config.get_system_cert_pem(), config.get_system_key_pem()
    if not token_url or not cert or not key:
      raise SystemTransportError("System auth (mtls) saknar konfiguration: SKATTEVERKET_SYSTEM_OAUTH_TOKEN_URL, _CERT_PEM_B64 och _KEY_PEM_B64 krävs.")
    params = {"grant_type": "client_credentials"}
    if scopes:
      params["scope"] = " ".join(scopes)
    client_id, client_secret = config.get_system_client_id(), config.get_system_client_secret()
    if client_id:
      params["client_id"] = client_id
    if client_secret:
      params["client_secret"] = client_secret
    url = require_https_url(token_url, "SKATTEVERKET_SYSTEM_OAUTH_TOKEN_URL")
    context = _client_ssl_context(cert, key, config.get_system_key_passphrase(), config.get_system_ca_pem())
    try:
      # https.request follows no redirects.
      async with httpx.AsyncClient(verify=context, timeout=_TIMEOUT_MS / 1000, follow_redirects=False) as client:
        response = await client.post(url, content=urlencode(params), headers={"Content-Type": "application/x-www-form-urlencoded"})
    except httpx.TimeoutException as e:
      raise SystemTransportError("Token endpoint timeout.") from e
    return _parse_token_response(response.status_code, response.text)


class PrivateKeyJwtTransport:
  """Client Credentials with an RFC 7523 signed client_assertion (plain TLS)."""

  async def fetch_token(self, scopes: list[str]) -> SystemTokenResult:
    token_url, key, client_id = config.get_system_token_url(), config.get_system_key_pem(), config.get_system_client_id()
    if not token_url or not key or not client_id:
      raise SystemTransportError("System auth (private_key_jwt) saknar konfiguration: SKATTEVERKET_SYSTEM_OAUTH_TOKEN_URL, _KEY_PEM_B64 och _CLIENT_ID krävs.")
    # The signed assertion is replayable until it expires: never over plaintext http.
    require_https_url(token_url, "SKATTEVERKET_SYSTEM_OAUTH_TOKEN_URL")
    now = int(time.time())
    claims = {"iss": client_id, "sub": client_id, "aud": token_url, "jti": str(uuid.uuid4()), "iat": now, "exp": now + 300}
    signing_input = f"{_b64(json.dumps({'alg': 'RS256', 'typ': 'JWT'}).encode())}.{_b64(json.dumps(claims).encode())}"
    passphrase = config.get_system_key_passphrase()
    private_key = serialization.load_pem_private_key(key.encode(), passphrase.encode() if passphrase else None)
    if not isinstance(private_key, rsa.RSAPrivateKey):
      raise SystemTransportError("System auth (private_key_jwt) kräver en RSA-nyckel.")
    signature = private_key.sign(signing_input.encode(), padding.PKCS1v15(), hashes.SHA256())
    params = {
      "grant_type": "client_credentials",
      "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
      "client_assertion": f"{signing_input}.{_b64(signature)}",
    }
    if scopes:
      params["scope"] = " ".join(scopes)
    response = await fetch_module.fetch(
      token_url,
      {
        "method": "POST",
        "headers": {"Content-Type": "application/x-www-form-urlencoded"},
        "body": urlencode(params),
        "signal": AbortSignal.timeout(_TIMEOUT_MS),
        # A 307/308 would hand the signed assertion to the redirect target, which could replay it.
        "redirect": "error",
      },
    )
    await response.aread()
    return _parse_token_response(response.status_code, response.text)


def _b64(raw: bytes) -> str:
  return base64.urlsafe_b64encode(raw).decode().rstrip("=")


class StubTransport:
  """Deterministic fake for tests and local development."""

  async def fetch_token(self, scopes: list[str]) -> SystemTokenResult:
    return SystemTokenResult("stub-system-token", int(time.time() * 1000) + 3600 * 1000)


def get_system_auth_transport() -> SystemAuthTransport:
  match config.get_system_auth_mechanism():
    case "stub":
      return StubTransport()
    case "private_key_jwt":
      return PrivateKeyJwtTransport()
    case _:
      return MtlsTransport()
