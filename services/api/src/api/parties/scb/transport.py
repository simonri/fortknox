"""One HTTPS call to SCB with the client certificate (port of src/lib/parties/scb/transport.ts, ported early by
parties.api.01).

Accounted used node:https for the client certificate. Here the .pfx is read with cryptography's PKCS#12 loader into an
ssl.SSLContext that httpx uses; the request, its timeout and the single retry on a dropped connection follow the TS.
"""

import asyncio
import json
import os
import ssl
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

import httpx
from cryptography.hazmat.primitives.serialization import BestAvailableEncryption, Encoding, PrivateFormat, pkcs12

from api.parties.scb.config import ScbConfig

type Method = Literal["GET", "POST"]


class ScbApiError(Exception):
  """An SCB företagsregister call failed with `status` (the body is kept, cut at 2000 characters)."""

  def __init__(self, message: str, status: int | None = None, body: str = "") -> None:
    super().__init__(message)
    self.status = status
    self.body = body


@dataclass(frozen=True, slots=True)
class ScbHttpResponse:
  status: int
  body: str


class ScbTimeout(Exception):
  """req.on('timeout') destroyed the request: 'SCB svarade inte i tid'."""


def _ssl_context(config: ScbConfig) -> ssl.SSLContext:
  key, cert, extra = pkcs12.load_key_and_certificates(config.pfx, config.passphrase.encode())
  ctx = ssl.create_default_context()
  if cert is None or key is None:
    return ctx
  chain = cert.public_bytes(Encoding.PEM) + b"".join(c.public_bytes(Encoding.PEM) for c in extra or [])
  password = os.urandom(16).hex().encode()
  key_pem = key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, BestAvailableEncryption(password))
  # load_cert_chain reads files only; the PEMs live for the call and the key is encrypted at rest.
  with tempfile.NamedTemporaryFile("wb", suffix=".pem", delete=True) as cf, tempfile.NamedTemporaryFile("wb", suffix=".pem", delete=True) as kf:
    cf.write(chain)
    cf.flush()
    kf.write(key_pem)
    kf.flush()
    ctx.load_cert_chain(cf.name, kf.name, password=password)
  return ctx


async def scb_request(config: ScbConfig, method: Method, path: str, json_body: Any = None) -> ScbHttpResponse:
  payload = None if json_body is None else json.dumps(json_body, ensure_ascii=False, separators=(",", ":")).encode()
  headers = {"Accept": "application/json"}
  if payload:
    headers["Content-Type"] = "application/json"
  try:
    async with httpx.AsyncClient(verify=_ssl_context(config), timeout=config.timeout_ms / 1000) as client:
      res = await client.request(method, config.base_url + path, content=payload, headers=headers)
  except httpx.TimeoutException as e:
    raise ScbTimeout("SCB svarade inte i tid") from e
  return ScbHttpResponse(status=res.status_code, body=res.content.decode("utf-8", errors="replace"))


def _is_transient(err: BaseException) -> bool:
  """ECONNRESET, ETIMEDOUT, ECONNREFUSED, EPIPE and EAI_AGAIN, a timeout, or a hung-up socket."""
  if isinstance(err, ScbTimeout | httpx.ConnectError | httpx.RemoteProtocolError | httpx.ReadError | httpx.WriteError):
    return True
  code = getattr(err, "code", None)
  if code in {"ECONNRESET", "ETIMEDOUT", "ECONNREFUSED", "EPIPE", "EAI_AGAIN"}:
    return True
  message = str(err).lower()
  return "svarade inte i tid" in message or "socket hang up" in message


type Requester = Callable[[ScbConfig, Method, str, Any], Awaitable[ScbHttpResponse]]


async def scb_json(config: ScbConfig, method: Method, path: str, json_body: Any = None, *, request: Requester | None = None, delay_ms: int = 400) -> Any:
  """One JSON call with a single retry on a dropped connection: SCB resets the TLS session now and then, and every
  request here is idempotent (counts, lists, lookups)."""
  send = request or scb_request
  try:
    res = await send(config, method, path, json_body)
  except Exception as err:
    if not _is_transient(err):
      raise
    await asyncio.sleep(delay_ms / 1000)
    res = await send(config, method, path, json_body)
  if res.status < 200 or res.status >= 300:
    raise ScbApiError(f"SCB svarade {res.status} på {method} {path}", res.status, res.body[:2000])
  try:
    return json.loads(res.body)
  except ValueError as e:
    raise ScbApiError(f"SCB svarade med något annat än JSON på {method} {path}", res.status, res.body[:2000]) from e
