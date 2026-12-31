"""The HTTP client of Bolagsverket's services (port of src/extensions/general/bolagsverket/__tests__/client.test.ts, and the requests,
answers and failures it left to the reader, against a server on this machine)."""

import asyncio
import base64
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from api.company_lookup.bolagsverket import client as client_module
from api.company_lookup.bolagsverket.client import (
  BOLAGSVERKET_ERROR_MESSAGES,
  HOSTS,
  BolagsverketApiError,
  BolagsverketClient,
  BolagsverketClientConfig,
  config_from_env,
  extract_felkod,
  is_bolagsverket_environment,
)
from api.settings import settings
from api.tests.skatteverket.token_endpoint import issue_identity, token_endpoint

PEM = "-----BEGIN CERTIFICATE-----\nabc\n-----END CERTIFICATE-----"


class TestConfigFromEnv:
  def test_defaults_to_the_test_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "BOLAGSVERKET_ENV", "")
    assert config_from_env().environment == "test"

  def test_rejects_an_invalid_environment_override(self) -> None:
    with pytest.raises(BolagsverketApiError, match="Ogiltig Bolagsverket-miljö 'banana', tillåtna värden: test, accept, prod."):
      config_from_env(environment="banana")

  def test_rejects_a_garbage_setting(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "BOLAGSVERKET_ENV", "production")
    with pytest.raises(BolagsverketApiError, match="Ogiltig Bolagsverket-miljö"):
      config_from_env()

  def test_knows_the_three_environments(self) -> None:
    assert [is_bolagsverket_environment(v) for v in ("test", "accept", "prod", "production", None, 1)] == [True, True, True, False, False, False]

  def test_takes_pem_material_as_it_is_or_in_base64(self, monkeypatch: pytest.MonkeyPatch) -> None:
    given = config_from_env(environment="accept", client_cert_pem=PEM, client_key_pem=PEM)
    assert given.client_cert_pem == PEM
    monkeypatch.setattr(settings, "BOLAGSVERKET_CLIENT_CERT", PEM)
    monkeypatch.setattr(settings, "BOLAGSVERKET_CLIENT_KEY", base64.b64encode(PEM.encode()).decode())
    configured = config_from_env()
    assert (configured.client_cert_pem, configured.client_key_pem, configured.ca_pem) == (PEM, PEM, None)
    assert "BEGIN" not in repr(configured)


class TestExtractFelkod:
  def test_from_json(self) -> None:
    assert extract_felkod('{"felkod":"4001","text":"fel"}') == "4001"
    assert extract_felkod('{"kod":7003}') == "7003"

  def test_from_lines(self) -> None:
    assert extract_felkod("4008=Filen innehåller tekniska fel") == "4008"
    assert extract_felkod("  \n 5006 = Dokumentet är för stort") == "5006"

  def test_not_from_years_or_ids_in_prose(self) -> None:
    assert extract_felkod("Räkenskapsåret 2026 kunde inte hanteras just nu") is None
    assert extract_felkod('{"message":"taxonomin för 2024 hittades inte (id 5008)"}') is None
    assert extract_felkod("Internt fel 9003 uppstod") is None


class TestErrors:
  def test_covers_the_documented_codes(self) -> None:
    for code in ("4001", "4003", "4005", "4008", "4010", "5006", "7003", "7006", "9003"):
      assert BOLAGSVERKET_ERROR_MESSAGES[code]

  def test_carries_the_status_and_the_body(self) -> None:
    error = BolagsverketApiError("Testfel", 400, "body")
    assert (str(error), error.status, error.body) == ("Testfel", 400, "body")


class TestClient:
  @pytest.mark.asyncio
  async def test_refuses_accept_and_prod_without_a_certificate(self) -> None:
    with pytest.raises(BolagsverketApiError, match="Organisationscertifikat saknas"):
      await BolagsverketClient(BolagsverketClientConfig("accept")).get_grunduppgifter("5560001111")

  def test_exposes_the_environment(self) -> None:
    assert BolagsverketClient(BolagsverketClientConfig("test")).environment == "test"
    assert BolagsverketClient(BolagsverketClientConfig("prod")).environment == "prod"


type _Answer = Callable[[asyncio.StreamWriter], Awaitable[None]]


def answer(body: Any, status: int = 200, *, missing: int = 0) -> _Answer:
  """An answer whose body is `missing` bytes short of what its headers promise."""
  payload = (body if isinstance(body, str) else json.dumps(body)).encode()

  async def write(writer: asyncio.StreamWriter) -> None:
    writer.write(f"HTTP/1.1 {status} X\r\nContent-Length: {len(payload) + missing}\r\nConnection: close\r\n\r\n".encode() + payload)

  return write


@dataclass
class Bolagsverket:
  """The service: what each call gets, in turn, and what was asked."""

  answers: list[_Answer] = field(default_factory=list)
  asked: list[tuple[str, str, Any]] = field(default_factory=list)

  async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    head = (await reader.readuntil(b"\r\n\r\n")).decode()
    method, target, _ = head.split("\r\n")[0].split(" ")
    length = next((int(line.split(":")[1]) for line in head.lower().split("\r\n") if line.startswith("content-length:")), 0)
    self.asked.append((method, target, json.loads(await reader.readexactly(length)) if length else None))
    try:
      await self.answers.pop(0)(writer)
      await writer.drain()
    except ConnectionError:
      pass
    writer.close()


@pytest_asyncio.fixture
async def bolagsverket(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Bolagsverket]:
  service = Bolagsverket()
  server = await asyncio.start_server(service.handle, "127.0.0.1", 0)
  monkeypatch.setitem(HOSTS, "test", f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/testapi")
  monkeypatch.setattr(client_module, "_RETRY_DELAY_SECONDS", 0)
  try:
    yield service
  finally:
    server.close()


@pytest.fixture
def client() -> BolagsverketClient:
  return BolagsverketClient(BolagsverketClientConfig("test", timeout_ms=200, deadline_ms=400))


@pytest.mark.asyncio
class TestRequests:
  async def test_the_hosts(self) -> None:
    assert HOSTS == {
      "test": "https://api-accept2.bolagsverket.se/testapi",
      "accept": "https://api-accept2.bolagsverket.se",
      "prod": "https://api.bolagsverket.se",
    }

  async def test_each_service_and_body(self, bolagsverket: Bolagsverket, client: BolagsverketClient) -> None:
    token = {"token": "t/1", "avtalstext": "a", "avtalstextAndrad": "2017-12-06"}
    receipt = {"handlingsinfo": {"idnummer": "49679", "sha256checksumma": "s"}, "url": "u", "orgnr": "5560001111"}
    bolagsverket.answers = [
      answer({"orgnr": "5560001111"}),
      answer({"typ": "arsred_saknas"}),
      answer(token),
      answer({"kontrollsumma": "k", "algoritm": "SHA-256"}),
      answer(token),
      answer({"orgnr": "5560001111", "utfall": None}),
      answer(receipt),
      answer(receipt),
      answer(""),
      answer(""),
      answer({"meddelanden": []}),
    ]
    assert await client.get_grunduppgifter("5560001111") == {"orgnr": "5560001111"}
    await client.get_arendestatus("5560001111")
    # The whole answer is passed on, not only the fields the schema names.
    assert await client.create_checksum_token("198001019879", "5560001111") == token
    await client.create_checksum("t/1", "Zg==")
    await client.create_inlamning_token("198001019879", "5560001111")
    await client.kontrollera("t/1", "Zg==", "arsredovisning_komplett")
    svar = await client.lamna_in(
      "t/1", undertecknare="198001019879", epostadresser=["å@example.com"], file_base64="Zg==", typ="revisionsberattelse", kvittensepostadresser=[]
    )
    assert svar == receipt
    await client.lamna_in(
      "t/1",
      undertecknare="198001019879",
      epostadresser=["a@example.com"],
      file_base64="Zg==",
      typ="arsredovisning_kompletteras",
      kvittensepostadresser=["k@example.com"],
      notifiering_epostadresser=["n@example.com"],
    )
    await client.create_subscription("https://app/webhook", "5560001111", "secret")
    await client.delete_subscription("https://app/webhook", "5560001111")
    await client.hamta_handelser(url="https://app/webhook", orgnr=["5560001111"], fromtidpunkt="2026-01-01")

    person = {"pnr": "198001019879", "orgnr": "5560001111"}
    assert bolagsverket.asked == [
      ("GET", "/testapi/hamta-arsredovisningsinformation/v1.4/grunduppgifter/5560001111", None),
      ("GET", "/testapi/hamta-arsredovisningsinformation/v1.4/arendestatus/5560001111", None),
      ("POST", "/testapi/hamta-arsredovisningsinformation/v1.1/skapa-inlamningtoken/", person),
      ("POST", "/testapi/hamta-arsredovisningsinformation/v1.1/skapa-kontrollsumma/t%2F1", {"fil": "Zg=="}),
      ("POST", "/testapi/lamna-in-arsredovisning/v2.1/skapa-inlamningtoken/", person),
      ("POST", "/testapi/lamna-in-arsredovisning/v2.1/kontrollera/t%2F1", {"handling": {"fil": "Zg==", "typ": "arsredovisning_komplett"}}),
      (
        "POST",
        "/testapi/lamna-in-arsredovisning/v2.1/inlamning/t%2F1",
        {"undertecknare": "198001019879", "epostadresser": ["å@example.com"], "handling": {"fil": "Zg==", "typ": "revisionsberattelse"}},
      ),
      (
        "POST",
        "/testapi/lamna-in-arsredovisning/v2.1/inlamning/t%2F1",
        {
          "undertecknare": "198001019879",
          "epostadresser": ["a@example.com"],
          "kvittensepostadresser": ["k@example.com"],
          "notifieringEpostadresser": ["n@example.com"],
          "handling": {"fil": "Zg==", "typ": "arsredovisning_kompletteras"},
        },
      ),
      (
        "POST",
        "/testapi/hantera-arsredovisningsprenumerationer/v2.0/handelseprenumeration/",
        {"prenumerationer": [{"url": "https://app/webhook", "orgnr": "5560001111", "auth": "secret"}]},
      ),
      (
        "DELETE",
        "/testapi/hantera-arsredovisningsprenumerationer/v2.0/handelseprenumeration/",
        {"url": "https://app/webhook", "orgnr": "5560001111"},
      ),
      (
        "POST",
        "/testapi/hamta-arsredovisningshandelser/v2.0/handelser/",
        {"url": "https://app/webhook", "orgnr": ["5560001111"], "fromtidpunkt": "2026-01-01"},
      ),
    ]

  async def test_a_get_is_tried_once_more_when_the_service_is_unavailable(self, bolagsverket: Bolagsverket, client: BolagsverketClient) -> None:
    bolagsverket.answers = [answer("", 503), answer({"orgnr": "1"})]
    assert await client.get_grunduppgifter("1") == {"orgnr": "1"}
    bolagsverket.answers = [answer("", 504), answer("", 503)]
    with pytest.raises(BolagsverketApiError, match="tillfälligt otillgänglig") as refused:
      await client.get_grunduppgifter("1")
    assert (refused.value.status, len(bolagsverket.asked)) == (503, 4)

  async def test_a_post_is_not_tried_again(self, bolagsverket: Bolagsverket, client: BolagsverketClient) -> None:
    bolagsverket.answers = [answer("", 503), answer({})]
    with pytest.raises(BolagsverketApiError):
      await client.create_inlamning_token("198001019879", "1")
    assert len(bolagsverket.asked) == 1

  @pytest.mark.parametrize(
    ("status", "body", "message"),
    [
      (400, '{"felkod":"4005"}', "Ingen träff på organisationsnumret hos Bolagsverket."),
      (400, '{"felkod":"4999"}', "Bolagsverket svarade med fel (HTTP 400)."),
      (404, "", "Ingen träff hos Bolagsverket (404)."),
      (302, "", "Bolagsverket svarade med fel (HTTP 302)."),
      (200, "<html>", "Oväntat svar från Bolagsverket (inte JSON)."),
    ],
  )
  async def test_words_a_refusal(self, bolagsverket: Bolagsverket, client: BolagsverketClient, status: int, body: str, message: str) -> None:
    bolagsverket.answers = [answer(body, status)]
    with pytest.raises(BolagsverketApiError) as refused:
      await client.get_grunduppgifter("1")
    assert (str(refused.value), refused.value.status, refused.value.body) == (message, status, body)

  async def test_keeps_the_start_of_a_long_error_body(self, bolagsverket: Bolagsverket, client: BolagsverketClient) -> None:
    bolagsverket.answers = [answer("x" * 3000, 500)]
    with pytest.raises(BolagsverketApiError) as refused:
      await client.get_grunduppgifter("1")
    assert len(refused.value.body) == 2000

  async def test_names_the_fields_of_an_answer_that_drifted(self, bolagsverket: Bolagsverket, client: BolagsverketClient) -> None:
    bolagsverket.answers = [answer({"handlingsinfo": {"idnummer": ""}, "url": "u"}), answer([])]
    with pytest.raises(BolagsverketApiError) as refused:
      await client.lamna_in("t", undertecknare="p", epostadresser=[], file_base64="", typ="arsredovisning_komplett")
    assert str(refused.value).split(" (inlamning): ") == [
      "Oväntat svarsformat från Bolagsverket",
      "; ".join(
        [
          "handlingsinfo.idnummer: Too small: expected string to have >=1 characters",
          "handlingsinfo.sha256checksumma: Invalid input: expected string, received undefined",
        ]
      ),
    ]
    with pytest.raises(BolagsverketApiError) as refused:
      await client.kontrollera("t", "", "arsredovisning_komplett")
    assert str(refused.value) == "Oväntat svarsformat från Bolagsverket (kontrollera): (root): Invalid input: expected object, received array"


_UNREACHABLE = "Kunde inte nå Bolagsverket ({}). Kontrollera brandväggsöppning och certifikat."


@pytest.mark.asyncio
class TestConnectionFailures:
  """The reasons are what Node named them (recorded with node:http against the same servers)."""

  async def _failure(self, bolagsverket: Bolagsverket, client: BolagsverketClient, service: _Answer) -> str:
    bolagsverket.answers = [service]
    with pytest.raises(BolagsverketApiError) as failed:
      await client.get_grunduppgifter("1")
    assert (failed.value.status, failed.value.body) == (0, "")
    return str(failed.value)

  async def test_silence(self, bolagsverket: Bolagsverket, client: BolagsverketClient) -> None:
    async def silent(_writer: asyncio.StreamWriter) -> None:
      await asyncio.sleep(0.5)

    assert await self._failure(bolagsverket, client, silent) == _UNREACHABLE.format("timeout")

  async def test_a_body_that_trickles_past_the_deadline(self, bolagsverket: Bolagsverket, client: BolagsverketClient) -> None:
    async def trickle(writer: asyncio.StreamWriter) -> None:
      await answer("", missing=100)(writer)
      for _ in range(16):
        writer.write(b"x")
        await writer.drain()
        await asyncio.sleep(0.05)

    assert await self._failure(bolagsverket, client, trickle) == _UNREACHABLE.format("tidsgränsen för hela anropet överskreds")

  async def test_a_connection_that_ends_mid_answer(self, bolagsverket: Bolagsverket, client: BolagsverketClient) -> None:
    message = await self._failure(bolagsverket, client, answer("abc", missing=100))
    assert message == "Anslutningen till Bolagsverket bröts mitt i svaret (aborted). Försök igen."

  async def test_a_connection_that_ends_before_the_answer(self, bolagsverket: Bolagsverket, client: BolagsverketClient) -> None:
    async def hang_up(_writer: asyncio.StreamWriter) -> None:
      return

    assert await self._failure(bolagsverket, client, hang_up) == _UNREACHABLE.format("socket hang up")

  async def test_nobody_listens(self, client: BolagsverketClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(HOSTS, "test", "http://127.0.0.1:1")
    with pytest.raises(BolagsverketApiError, match=r"^Kunde inte nå Bolagsverket \(.+\)\. Kontrollera"):
      await client.get_grunduppgifter("1")


@pytest.mark.asyncio
async def test_presents_the_organisationscertifikat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  identity = issue_identity()
  async with token_endpoint(identity, tmp_path) as endpoint:
    endpoint.body = '{"token":"t","avtalstext":"a","avtalstextAndrad":"b"}'
    monkeypatch.setitem(HOSTS, "accept", f"https://127.0.0.1:{endpoint.port}")
    config = config_from_env(environment="accept", client_cert_pem=identity.cert_pem, client_key_pem=identity.key_pem, ca_pem=identity.ca_pem)
    assert (await BolagsverketClient(config).create_inlamning_token("198001019879", "5560001111"))["token"] == "t"
    assert endpoint.presented == [{"commonName": "Fortknox test"}]
