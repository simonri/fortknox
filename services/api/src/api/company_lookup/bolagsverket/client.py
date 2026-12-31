"""The HTTP client of Bolagsverket's REST services for digital inlämning (port of
src/extensions/general/bolagsverket/lib/client.ts).

Environments per Anslutningsanvisning v1.7 section 3:
- test: https://api-accept2.bolagsverket.se/testapi/... (no client certificate; static data for orgnr 1234567890 and 1234567891; needs a
  firewall opening ordered from api@bolagsverket.se)
- accept: https://api-accept2.bolagsverket.se/... (mTLS)
- prod: https://api.bolagsverket.se/... (mTLS)

mTLS uses an Expisoft or Steria organisationscertifikat whose SERIALNUMBER is `16` and the supplier's 10-digit orgnr (5.3). The certificate
and key come from the deployment's settings only (FORTKNOX_BOLAGSVERKET_CLIENT_CERT, _KEY, _CA), never from extension_data: every member
of the company can read that."""

import asyncio
import os
import ssl
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, TypeGuard, cast, get_args

import httpx

from api.common.js_error import js_slice, js_trim
from api.common.js_json import js_number, js_stringify, json_parse
from api.common.zod import ZodModel, compile_js_regex, safe_parse
from api.company_lookup.bolagsverket.schemas import InlamningSvarSchema, InlamningTokenSvarSchema, KontrolleraSvarSchema, KontrollsummaSvarSchema
from api.company_lookup.bolagsverket.types import (
  ArendestatusSvar,
  BolagsverketEnvironment,
  GrunduppgifterSvar,
  HamtaHandelserSvar,
  HandlingTyp,
  InlamningSvar,
  InlamningTokenSvar,
  KontrolleraSvar,
  KontrollsummaSvar,
)
from api.mailer.community_templates import encode_uri_component
from api.mailer.standard_webhook import node_base64_decode
from api.settings import settings

BOLAGSVERKET_ENVIRONMENTS: tuple[BolagsverketEnvironment, ...] = get_args(BolagsverketEnvironment.__value__)

HOSTS: dict[BolagsverketEnvironment, str] = {
  "test": "https://api-accept2.bolagsverket.se/testapi",
  "accept": "https://api-accept2.bolagsverket.se",
  "prod": "https://api.bolagsverket.se",
}

BOLAGSVERKET_ERROR_MESSAGES: dict[str, str] = {
  "4001": "Dokumentet är inte en giltig iXBRL-fil.",
  "4002": "Programvaruversionen stöds inte längre av Bolagsverkets tjänst.",
  "4003": "Ogiltigt organisationsnummer.",
  "4004": "Organisationsnumret avser inte ett aktiebolag.",
  "4005": "Ingen träff på organisationsnumret hos Bolagsverket.",
  "4007": "Ogiltigt personnummer.",
  "4008": "Filen innehåller ett eller flera tekniska fel.",
  "4010": "Årsredovisningen är upprättad i en taxonomiversion som Bolagsverket inte längre stödjer.",
  "4011": "Tjänsten stödjer inte den här företagsformen.",
  "5001": "Dokumentet saknar eller har tom title-tagg.",
  "5002": "Dokumentet är inte en iXBRL-fil.",
  "5006": "Dokumentet överstiger tillåten maxstorlek (5 MB).",
  "5008": "Dokumentet är inte kodat i UTF-8.",
  "5009": "Dokumentet saknar taggning av programvara och/eller programversion.",
  "7003": "Felaktig token: skapa en ny inlämningstoken och försök igen.",
  "7004": "Dokumentet innehåller skadlig kod.",
  "7006": "Årsredovisningen kan inte skickas in eftersom företaget är avvecklat.",
  "7007": "Tjänsten stödjer inte digital inlämning för den här företagsformen.",
  "9003": "Icke godkänd användare av tjänsten: kontrollera certifikat och avtal med Bolagsverket.",
}
"""The API's felkoder (GUIDE Appendix A 6.2) in words for the user."""

_INFORMATION = "hamta-arsredovisningsinformation/v1.4"
_KONTROLLSUMMA = "hamta-arsredovisningsinformation/v1.1"
_INLAMNING = "lamna-in-arsredovisning/v2.1"
_PRENUMERATIONER = "hantera-arsredovisningsprenumerationer/v2.0"
_HANDELSER = "hamta-arsredovisningshandelser/v2.0"

_CERT_SETTINGS = "FORTKNOX_BOLAGSVERKET_CLIENT_CERT/FORTKNOX_BOLAGSVERKET_CLIENT_KEY"
_RETRY_DELAY_SECONDS = 0.3
_FELKOD = compile_js_regex(r"^[4579]\d{3}$")
_FELKOD_LINE = compile_js_regex(r"(?:^|[\r\n])\s*([4579]\d{3})\s*=")

type _Method = Literal["GET", "POST", "DELETE"]


def is_bolagsverket_environment(value: Any) -> TypeGuard[BolagsverketEnvironment]:
  return isinstance(value, str) and value in BOLAGSVERKET_ENVIRONMENTS


class BolagsverketApiError(Exception):
  """A call to Bolagsverket failed: `status` is the answer's HTTP status, 0 when there was none."""

  def __init__(self, message: str, status: int, body: str) -> None:
    super().__init__(message)
    self.message = message
    self.status = status
    self.body = body


@dataclass(frozen=True, slots=True)
class BolagsverketClientConfig:
  environment: BolagsverketEnvironment
  # PEM: required for accept and prod, ignored for test.
  client_cert_pem: str | None = field(default=None, repr=False)
  client_key_pem: str | None = field(default=None, repr=False)
  ca_pem: str | None = field(default=None, repr=False)
  # Of silence on the socket.
  timeout_ms: int = 30_000
  # Of the whole request, so a body that trickles in is bounded too.
  deadline_ms: int = 90_000


def _pem_setting(value: str) -> str | None:
  """A PEM as it is or base64-wrapped, for platforms that dislike newlines in an environment variable."""
  if not value:
    return None
  return value if "-----BEGIN" in value else node_base64_decode(value).decode("utf-8", errors="replace")


def config_from_env(
  *, environment: str | None = None, client_cert_pem: str | None = None, client_key_pem: str | None = None, ca_pem: str | None = None
) -> BolagsverketClientConfig:
  """The deployment's settings; the extension overrides the environment per company (checked and capped in extension.py)."""
  chosen = environment if environment is not None else settings.BOLAGSVERKET_ENV or "test"
  if not is_bolagsverket_environment(chosen):
    raise BolagsverketApiError(f"Ogiltig Bolagsverket-miljö '{chosen}', tillåtna värden: {', '.join(BOLAGSVERKET_ENVIRONMENTS)}.", 0, "")
  return BolagsverketClientConfig(
    environment=chosen,
    client_cert_pem=client_cert_pem if client_cert_pem is not None else _pem_setting(settings.BOLAGSVERKET_CLIENT_CERT),
    client_key_pem=client_key_pem if client_key_pem is not None else _pem_setting(settings.BOLAGSVERKET_CLIENT_KEY),
    ca_pem=ca_pem if ca_pem is not None else _pem_setting(settings.BOLAGSVERKET_CA),
  )


@dataclass(frozen=True, slots=True)
class _HttpResponse:
  status: int
  body: str


def _client_certificate_context(cert: str, key: str, ca: str | None) -> ssl.SSLContext:
  context = ssl.create_default_context(cadata=ca or None)
  # load_cert_chain reads files only: a private (0600) one, gone as soon as it is read.
  fd, name = tempfile.mkstemp(suffix=".pem")
  try:
    with os.fdopen(fd, "w") as file:
      file.write(f"{cert.rstrip()}\n{key.rstrip()}\n")
    # An encrypted key raises instead of prompting on a terminal.
    context.load_cert_chain(name, password="")
  finally:
    Path(name).unlink()
  return context


def _tls(config: BolagsverketClientConfig) -> ssl.SSLContext | bool:
  if config.environment == "test":
    return True
  if not config.client_cert_pem or not config.client_key_pem:
    raise BolagsverketApiError(f"Organisationscertifikat saknas: miljövariablerna {_CERT_SETTINGS} krävs för acceptans- och produktionsmiljön.", 0, "")
  return _client_certificate_context(config.client_cert_pem, config.client_key_pem, config.ca_pem)


def _failure_reason(error: Exception) -> str:
  """What Node called the failure, which the message quotes."""
  if isinstance(error, httpx.TimeoutException):
    return "timeout"
  if isinstance(error, TimeoutError):
    return "tidsgränsen för hela anropet överskreds"
  if isinstance(error, httpx.RemoteProtocolError):
    return "socket hang up"
  if isinstance(error, httpx.ReadError):
    return "read ECONNRESET"
  return str(error)


async def _raw_request(config: BolagsverketClientConfig, method: _Method, url: str, json_body: Any = None) -> _HttpResponse:
  headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
  payload = None if json_body is None else js_stringify(json_body).encode()
  if payload is not None:
    headers["Content-Type"] = "application/json"
  verify = _tls(config)
  answered = False
  try:
    async with (
      asyncio.timeout(config.deadline_ms / 1000),
      httpx.AsyncClient(verify=verify, timeout=config.timeout_ms / 1000, follow_redirects=False) as client,
      client.stream(method, url, content=payload, headers=headers) as response,
    ):
      answered = True
      body = await response.aread()
  except (httpx.TransportError, TimeoutError) as error:
    if answered and isinstance(error, httpx.RemoteProtocolError):
      raise BolagsverketApiError("Anslutningen till Bolagsverket bröts mitt i svaret (aborted). Försök igen.", 0, "") from error
    message = f"Kunde inte nå Bolagsverket ({_failure_reason(error)}). Kontrollera brandväggsöppning och certifikat."
    raise BolagsverketApiError(message, 0, "") from error
  return _HttpResponse(response.status_code, body.decode("utf-8", errors="replace"))


def extract_felkod(body: str) -> str | None:
  """The felkod of an error body: `{"felkod":"NNNN"}`-style JSON or "NNNN=text" lines (GUIDE Appendix A 6.2). Anchored to those two shapes:
  a bare four-digit match would take the years and ids in prose for codes."""
  try:
    parsed = json_parse(body)
  except (ValueError, RecursionError):
    parsed = None
  if isinstance(parsed, dict):
    for name in ("felkod", "kod"):
      value = parsed.get(name)
      code = js_number(value) if isinstance(value, int | float) and not isinstance(value, bool) else value
      if isinstance(code, str) and _FELKOD.search(code):
        return code
  match = _FELKOD_LINE.search(body)
  return match.group(1) if match else None


def _api_error(status: int, body: str) -> BolagsverketApiError:
  felkod = extract_felkod(body)
  message = BOLAGSVERKET_ERROR_MESSAGES.get(felkod) if felkod else None
  if message is None:
    if status == 404:
      message = "Ingen träff hos Bolagsverket (404)."
    elif status in (503, 504):
      message = "Bolagsverkets tjänst är tillfälligt otillgänglig: försök igen om en stund."
    else:
      message = f"Bolagsverket svarade med fel (HTTP {status})."
  return BolagsverketApiError(message, status, js_slice(body, 2_000))


async def _request_json(
  config: BolagsverketClientConfig, method: _Method, url: str, json_body: Any = None, *, schema: type[ZodModel] | None = None, endpoint: str = ""
) -> Any:
  """The parsed answer (None when it is empty), checked against `schema` when given: the schemas pin only the fields that are read, and the
  answer is passed on whole."""
  response = await _raw_request(config, method, url, json_body)
  # One more try for a GET when the service is unavailable for the moment.
  if method == "GET" and response.status in (503, 504):
    await asyncio.sleep(_RETRY_DELAY_SECONDS)
    response = await _raw_request(config, method, url, json_body)
  if not 200 <= response.status < 300:
    raise _api_error(response.status, response.body)
  if not js_trim(response.body):
    return None
  try:
    parsed = json_parse(response.body)
  except (ValueError, RecursionError) as error:
    raise BolagsverketApiError("Oväntat svar från Bolagsverket (inte JSON).", response.status, js_slice(response.body, 500)) from error
  if schema is not None:
    result = safe_parse(schema, parsed)
    if result.error is not None:
      issues = "; ".join(f"{'.'.join(str(p) for p in issue.path) or '(root)'}: {issue.message}" for issue in result.error.issues)
      raise BolagsverketApiError(f"Oväntat svarsformat från Bolagsverket ({endpoint}): {issues}", response.status, js_slice(response.body, 500))
  return parsed


class BolagsverketClient:
  def __init__(self, config: BolagsverketClientConfig) -> None:
    self._config = config

  @property
  def environment(self) -> BolagsverketEnvironment:
    return self._config.environment

  def _url(self, service: str, path: str) -> str:
    return f"{HOSTS[self._config.environment]}/{service}{path}"

  # ── informationstjänster (GUIDE 5.2) ──

  async def get_grunduppgifter(self, orgnr: str) -> GrunduppgifterSvar:
    url = self._url(_INFORMATION, f"/grunduppgifter/{encode_uri_component(orgnr)}")
    return cast("GrunduppgifterSvar", await _request_json(self._config, "GET", url))

  async def get_arendestatus(self, orgnr: str) -> ArendestatusSvar:
    url = self._url(_INFORMATION, f"/arendestatus/{encode_uri_component(orgnr)}")
    return cast("ArendestatusSvar", await _request_json(self._config, "GET", url))

  async def create_checksum_token(self, pnr: str, orgnr: str) -> InlamningTokenSvar:
    """The token for skapa-kontrollsumma (the information service, v1.1)."""
    url = self._url(_KONTROLLSUMMA, "/skapa-inlamningtoken/")
    body = {"pnr": pnr, "orgnr": orgnr}
    svar = await _request_json(self._config, "POST", url, body, schema=InlamningTokenSvarSchema, endpoint="skapa-inlamningtoken (kontrollsumma)")
    return cast("InlamningTokenSvar", svar)

  async def create_checksum(self, token: str, file_base64: str) -> KontrollsummaSvar:
    url = self._url(_KONTROLLSUMMA, f"/skapa-kontrollsumma/{encode_uri_component(token)}")
    svar = await _request_json(self._config, "POST", url, {"fil": file_base64}, schema=KontrollsummaSvarSchema, endpoint="skapa-kontrollsumma")
    return cast("KontrollsummaSvar", svar)

  # ── inlämning (GUIDE 5.3) ──

  async def create_inlamning_token(self, pnr: str, orgnr: str) -> InlamningTokenSvar:
    url = self._url(_INLAMNING, "/skapa-inlamningtoken/")
    svar = await _request_json(self._config, "POST", url, {"pnr": pnr, "orgnr": orgnr}, schema=InlamningTokenSvarSchema, endpoint="skapa-inlamningtoken")
    return cast("InlamningTokenSvar", svar)

  async def kontrollera(self, token: str, file_base64: str, typ: HandlingTyp) -> KontrolleraSvar:
    url = self._url(_INLAMNING, f"/kontrollera/{encode_uri_component(token)}")
    body = {"handling": {"fil": file_base64, "typ": typ}}
    return cast("KontrolleraSvar", await _request_json(self._config, "POST", url, body, schema=KontrolleraSvarSchema, endpoint="kontrollera"))

  async def lamna_in(
    self,
    token: str,
    *,
    undertecknare: str,
    epostadresser: list[str],
    file_base64: str,
    typ: HandlingTyp,
    kvittensepostadresser: list[str] | None = None,
    notifiering_epostadresser: list[str] | None = None,
  ) -> InlamningSvar:
    url = self._url(_INLAMNING, f"/inlamning/{encode_uri_component(token)}")
    body: dict[str, Any] = {"undertecknare": undertecknare, "epostadresser": epostadresser}
    if kvittensepostadresser:
      body["kvittensepostadresser"] = kvittensepostadresser
    if notifiering_epostadresser:
      body["notifieringEpostadresser"] = notifiering_epostadresser
    body["handling"] = {"fil": file_base64, "typ": typ}
    return cast("InlamningSvar", await _request_json(self._config, "POST", url, body, schema=InlamningSvarSchema, endpoint="inlamning"))

  # ── händelser (GUIDE 5.4) ──

  async def create_subscription(self, url: str, orgnr: str, auth: str) -> None:
    """Idempotent: an existing (url, orgnr) pair gets 6 more months."""
    endpoint = self._url(_PRENUMERATIONER, "/handelseprenumeration/")
    await _request_json(self._config, "POST", endpoint, {"prenumerationer": [{"url": url, "orgnr": orgnr, "auth": auth}]})

  async def delete_subscription(self, url: str, orgnr: str) -> None:
    await _request_json(self._config, "DELETE", self._url(_PRENUMERATIONER, "/handelseprenumeration/"), {"url": url, "orgnr": orgnr})

  async def hamta_handelser(self, *, url: str, orgnr: list[str], fromtidpunkt: str | None = None, tomtidpunkt: str | None = None) -> HamtaHandelserSvar:
    """The events of missed webhooks, which Bolagsverket keeps for about a year."""
    body: dict[str, Any] = {"url": url, "orgnr": orgnr}
    if fromtidpunkt is not None:
      body["fromtidpunkt"] = fromtidpunkt
    if tomtidpunkt is not None:
      body["tomtidpunkt"] = tomtidpunkt
    return cast("HamtaHandelserSvar", await _request_json(self._config, "POST", self._url(_HANDELSER, "/handelser/"), body))
