"""Ports of src/extensions/general/skatteverket/__tests__/system-auth.test.ts, system-auth-transport.test.ts and
system-auth-private-key-jwt.test.ts: the platform's own (Client Credentials) token. The TS faked node:https; here the mTLS transport
makes its call to a TLS server that demands the organisation certificate."""

import asyncio
import base64
import json
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
import pytest_asyncio
from api.common import fetch as fetch_module
from api.settings import settings
from api.skatteverket.system_auth import token_provider, transport
from api.skatteverket.system_auth.config import (
  get_system_auth_mechanism,
  get_system_auth_mode,
  get_system_cert_info,
  get_system_scopes,
  is_system_auth_configured,
)
from api.skatteverket.system_auth.token_provider import SystemAuthUnavailableError, get_system_access_token, invalidate_system_token
from api.skatteverket.system_auth.transport import MtlsTransport, PrivateKeyJwtTransport, SystemTokenResult, SystemTransportError
from api.tests.skatteverket.token_endpoint import Identity, TokenEndpoint, issue_identity, pem_setting, token_endpoint
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID

type Configure = Callable[..., None]

CERT = pem_setting("-----BEGIN CERTIFICATE-----\nx\n-----END CERTIFICATE-----")
KEY = pem_setting("-----BEGIN PRIVATE KEY-----\nx\n-----END PRIVATE KEY-----")
JWT_URL = "https://sysoauth.test.example/token"


@pytest.fixture(autouse=True)
def configure(monkeypatch: pytest.MonkeyPatch) -> Configure:
  """Sets SKATTEVERKET_SYSTEM_* settings, which all start out unset."""

  def set_(**values: str) -> None:
    for name, value in values.items():
      monkeypatch.setattr(settings, f"SKATTEVERKET_SYSTEM_{name}", value)

  names = "AUTH_MODE AUTH_MECHANISM OAUTH_TOKEN_URL CLIENT_ID CLIENT_SECRET SCOPES CERT_PEM_B64 KEY_PEM_B64 KEY_PASSPHRASE CA_PEM_B64"
  set_(**dict.fromkeys(names.split(), ""))
  token_provider.reset_system_token_cache_for_tests()
  return set_


@pytest.fixture(scope="module")
def identity() -> Identity:
  return issue_identity()


@pytest.fixture(scope="module")
def key() -> rsa.RSAPrivateKey:
  return rsa.generate_private_key(public_exponent=65537, key_size=2048)


class TestConfig:
  def test_defaults_to_mode_off_and_mechanism_mtls(self) -> None:
    assert (get_system_auth_mode(), get_system_auth_mechanism()) == ("off", "mtls")

  @pytest.mark.parametrize(("raw", "mode"), [("shadow", "shadow"), ("ON", "on"), ("banana", "off")])
  def test_parses_valid_modes_and_rejects_garbage(self, configure: Configure, raw: str, mode: str) -> None:
    configure(AUTH_MODE=raw)
    assert get_system_auth_mode() == mode

  def test_is_unconfigured_in_mode_off_and_configured_with_stub_and_on(self, configure: Configure) -> None:
    assert not is_system_auth_configured()
    configure(AUTH_MODE="on", AUTH_MECHANISM="stub")
    assert is_system_auth_configured()

  def test_mtls_requires_the_token_url_the_certificate_and_the_key(self, configure: Configure) -> None:
    configure(AUTH_MODE="on", AUTH_MECHANISM="mtls")
    material = {"OAUTH_TOKEN_URL": "https://oauth2.test.skatteverket.se/token", "CERT_PEM_B64": CERT, "KEY_PEM_B64": KEY}
    for name, value in material.items():
      assert not is_system_auth_configured()
      configure(**{name: value})
    assert is_system_auth_configured()

  def test_parses_scopes_with_skatteverkets_own_names_as_the_default(self, configure: Configure) -> None:
    # Skattekonto is `ska`: a token without it gets a 403 on every saldo read and grant probe.
    assert get_system_scopes() == ["ska", "momsdeklaration", "obr"]
    configure(SCOPES="a  b")
    assert get_system_scopes() == ["a", "b"]

  def test_no_cert_info_when_the_pem_cannot_be_parsed(self, configure: Configure) -> None:
    configure(CERT_PEM_B64=pem_setting("-----BEGIN CERTIFICATE-----\ngarbage\n-----END CERTIFICATE-----"))
    assert get_system_cert_info() is None

  @pytest.mark.parametrize(("days", "soon"), [(31, False), (30, True)])
  def test_cert_info_warns_thirty_days_ahead(self, configure: Configure, days: int, soon: bool) -> None:
    configure(CERT_PEM_B64=pem_setting(issue_identity(valid_days=days).cert_pem))
    info = get_system_cert_info()
    assert info is not None
    assert (info.subject, info.days_until_expiry, info.expires_soon) == ("CN=Fortknox test", days, soon)

  def test_the_subject_reads_as_node_prints_it(self, configure: Configure) -> None:
    # The expected text is Node 24's X509Certificate.subject for the same name.
    rdns = [
      [(NameOID.COUNTRY_NAME, "SE")],
      [(NameOID.ORGANIZATION_NAME, "Arcim Technology, AB")],
      [(NameOID.ORGANIZATION_IDENTIFIER, "VATSE-1"), (NameOID.SERIAL_NUMBER, "165599999999")],
      [(NameOID.STREET_ADDRESS, "Gatan 1")],
      [(NameOID.GIVEN_NAME, "Åsa")],
      [(NameOID.SURNAME, "Ek")],
      [(NameOID.TITLE, "VD")],
      [(NameOID.EMAIL_ADDRESS, "a@example.se")],
    ]
    subject = x509.Name([x509.RelativeDistinguishedName([x509.NameAttribute(oid, value) for oid, value in rdn]) for rdn in rdns])
    configure(CERT_PEM_B64=pem_setting(issue_identity(subject=subject).cert_pem))
    info = get_system_cert_info()
    assert info is not None
    assert info.subject.split("\n") == [
      "C=SE",
      "O=Arcim Technology\\, AB",
      "organizationIdentifier=VATSE-1 + serialNumber=165599999999",
      "street=Gatan 1",
      "GN=Åsa",
      "SN=Ek",
      "title=VD",
      "emailAddress=a@example.se",
    ]


class Minting:
  """The transport handed in: answers each mint in turn, an exception by raising it."""

  def __init__(self) -> None:
    self.answers: list[SystemTokenResult | Exception] = []
    self.mints = 0
    self.gate: asyncio.Event | None = None

  def will_mint(self, token: str, *, expires_in_ms: int = 3_600_000) -> None:
    self.answers.append(SystemTokenResult(token, round(time.time() * 1000) + expires_in_ms))

  async def fetch_token(self, _scopes: list[str]) -> SystemTokenResult:
    self.mints += 1
    if self.gate:
      await self.gate.wait()
    result = self.answers.pop(0)
    if isinstance(result, Exception):
      raise result
    return result


@pytest.mark.asyncio
class TestTokenProvider:
  @pytest.fixture
  def minting(self, configure: Configure, monkeypatch: pytest.MonkeyPatch) -> Minting:
    configure(AUTH_MODE="on", AUTH_MECHANISM="stub")
    minting = Minting()
    monkeypatch.setattr(transport, "get_system_auth_transport", lambda: minting)
    return minting

  async def test_unconfigured_is_unavailable_and_mints_nothing(self, minting: Minting, configure: Configure) -> None:
    configure(AUTH_MODE="off")
    with pytest.raises(SystemAuthUnavailableError):
      await get_system_access_token()
    assert minting.mints == 0

  async def test_mints_once_and_serves_from_the_cache_until_invalidated(self, minting: Minting) -> None:
    minting.will_mint("tok-1")
    assert [await get_system_access_token(), await get_system_access_token()] == ["tok-1", "tok-1"]
    assert minting.mints == 1
    invalidate_system_token()
    minting.will_mint("tok-2")
    assert await get_system_access_token() == "tok-2"
    assert minting.mints == 2

  async def test_mints_again_when_the_cached_token_is_within_the_refresh_margin(self, minting: Minting) -> None:
    minting.will_mint("short", expires_in_ms=60_000)
    assert await get_system_access_token() == "short"
    minting.will_mint("fresh")
    assert await get_system_access_token() == "fresh"
    assert minting.mints == 2

  async def test_concurrent_mints_are_one_call(self, minting: Minting) -> None:
    minting.gate = asyncio.Event()
    minting.will_mint("tok-x")
    waiting = asyncio.gather(get_system_access_token(), get_system_access_token())
    await asyncio.sleep(0.01)
    minting.gate.set()
    assert await waiting == ["tok-x", "tok-x"]
    assert minting.mints == 1

  async def test_a_failed_mint_is_unavailable_and_is_not_cached(self, minting: Minting) -> None:
    minting.answers.append(RuntimeError("handshake failed"))
    with pytest.raises(SystemAuthUnavailableError, match="handshake failed"):
      await get_system_access_token()
    minting.will_mint("recovered")
    assert await get_system_access_token() == "recovered"


@pytest.mark.asyncio
class TestMtlsTransport:
  @pytest_asyncio.fixture
  async def endpoint(self, identity: Identity, configure: Configure, tmp_path: Path) -> AsyncIterator[TokenEndpoint]:
    async with token_endpoint(identity, tmp_path) as endpoint:
      configure(
        OAUTH_TOKEN_URL=endpoint.url,
        CERT_PEM_B64=pem_setting(identity.cert_pem),
        KEY_PEM_B64=pem_setting(identity.key_pem),
        CA_PEM_B64=pem_setting(identity.ca_pem),
      )
      yield endpoint

  async def test_answers_the_token_of_a_200(self, endpoint: TokenEndpoint) -> None:
    before = time.time() * 1000
    result = await MtlsTransport().fetch_token(["skattekonto"])
    assert result.access_token == "tok-1"
    assert before + 600_000 - 1 <= result.expires_at <= time.time() * 1000 + 600_000

  async def test_raises_when_the_connection_drops_mid_body_instead_of_hanging(self, endpoint: TokenEndpoint) -> None:
    endpoint.body, endpoint.drops = '{"access_token":"tok', True
    with pytest.raises(httpx.RemoteProtocolError):
      await MtlsTransport().fetch_token(["skattekonto"])

  async def test_raises_on_a_refusal(self, endpoint: TokenEndpoint) -> None:
    endpoint.status, endpoint.body = 401, '{"error":"invalid_client"}'
    with pytest.raises(SystemTransportError, match=r"svarade med 401: .*invalid_client"):
      await MtlsTransport().fetch_token([])

  async def test_raises_when_the_connection_is_refused(self, endpoint: TokenEndpoint, configure: Configure, unused_tcp_port: int) -> None:
    configure(OAUTH_TOKEN_URL=f"https://127.0.0.1:{unused_tcp_port}/token")
    with pytest.raises(httpx.ConnectError):
      await MtlsTransport().fetch_token([])

  async def test_refuses_an_http_token_url_before_anything_leaves(self, endpoint: TokenEndpoint, configure: Configure) -> None:
    configure(OAUTH_TOKEN_URL="http://oauth2.test.skatteverket.se/token")
    with pytest.raises(ValueError, match="SKATTEVERKET_SYSTEM_OAUTH_TOKEN_URL must be https"):
      await MtlsTransport().fetch_token([])
    assert endpoint.forms == []

  async def test_valfritt_certifikat_sends_id_and_secret_with_the_certificate_on_the_handshake(self, endpoint: TokenEndpoint, configure: Configure) -> None:
    configure(CLIENT_ID="sys-client", CLIENT_SECRET="sys-secret")
    await MtlsTransport().fetch_token(["ska", "momsdeklaration", "obr"])
    assert endpoint.forms == [
      {"grant_type": "client_credentials", "client_id": "sys-client", "client_secret": "sys-secret", "scope": "ska momsdeklaration obr"}
    ]
    assert endpoint.presented == [{"commonName": "Fortknox test"}]

  async def test_utpekat_certifikat_sends_no_secret(self, endpoint: TokenEndpoint, configure: Configure) -> None:
    configure(CLIENT_ID="sys-client")
    await MtlsTransport().fetch_token(["obr"])
    assert endpoint.forms == [{"grant_type": "client_credentials", "client_id": "sys-client", "scope": "obr"}]


@pytest.mark.asyncio
class TestPrivateKeyJwtTransport:
  @pytest.fixture
  def sent(self, key: rsa.RSAPrivateKey, configure: Configure, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    configure(OAUTH_TOKEN_URL=JWT_URL, CLIENT_ID="system-client", KEY_PEM_B64=pem_setting(pem.decode()))
    calls: list[tuple[str, dict[str, Any]]] = []

    async def fetch(url: str, init: dict[str, Any]) -> httpx.Response:
      calls.append((url, init))
      return httpx.Response(200, json={"access_token": "sys-tok", "expires_in": 600})

    monkeypatch.setattr(fetch_module, "fetch", fetch)
    return calls

  async def test_refuses_redirects_so_the_signed_assertion_never_reaches_another_host(
    self, sent: list[tuple[str, dict[str, Any]]], key: rsa.RSAPrivateKey
  ) -> None:
    assert (await PrivateKeyJwtTransport().fetch_token(["agd"])).access_token == "sys-tok"
    [(url, init)] = sent
    assert (url, init["redirect"]) == (JWT_URL, "error")
    form = {name: values[0] for name, values in parse_qs(init["body"]).items()}
    assert (form["grant_type"], form["scope"]) == ("client_credentials", "agd")

    signed, signature = form["client_assertion"].rsplit(".", 1)
    key.public_key().verify(_unb64(signature), signed.encode(), padding.PKCS1v15(), hashes.SHA256())
    claims = json.loads(_unb64(signed.split(".")[1]))
    assert (claims["iss"], claims["sub"], claims["aud"]) == ("system-client", "system-client", JWT_URL)
    assert claims["exp"] - claims["iat"] == 300

  async def test_refuses_a_plaintext_token_url_before_the_assertion_leaves(self, sent: list[tuple[str, dict[str, Any]]], configure: Configure) -> None:
    configure(OAUTH_TOKEN_URL="http://sysoauth.test.example/token")
    with pytest.raises(ValueError, match="SKATTEVERKET_SYSTEM_OAUTH_TOKEN_URL must be https"):
      await PrivateKeyJwtTransport().fetch_token(["agd"])
    assert sent == []


def _unb64(part: str) -> bytes:
  return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))
