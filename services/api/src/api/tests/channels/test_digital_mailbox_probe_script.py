"""scripts/digital-mailboxes/probe.ts as `api.cli digital-mailboxes`. Accounted had no tests for it."""

from collections.abc import Callable, Iterator

import httpx
import pytest
from api.cli.digital_mailboxes import app
from api.common import fetch as fetch_module
from api.notifications.digital_mailboxes import providers
from api.settings import settings
from api.tests.channels.billo_fake import HOSTS, ORG, PNR, VAT, answer, body_of
from click.testing import Result
from typer.testing import CliRunner

KIVRA = "https://sender.sandbox-api.kivra.com"
CREDENTIALS = {
  "KIVRA_CLIENT_ID": "tenant-id",
  "KIVRA_CLIENT_SECRET": "tenant-secret",
  "KIVRA_PARTNER_CLIENT_ID": "partner-id",
  "KIVRA_PARTNER_CLIENT_SECRET": "partner-secret",
  "KIVRA_ONBOARDING_URL": "https://kivra.example/activate",
  "BILLO_PARTNER_API_KEY": "billo-key",
  "BILLO_SENDER_CLIENT_ID": "sender-id",
  "BILLO_SENDER_CLIENT_SECRET": "sender-secret",
}
SECRETS = ("tenant-secret", "partner-secret", "billo-key", "sender-secret", "issued-token")


class Sandboxes:
  """Kivra and Billo behind one transport: an answer per URL, tokens issued on their own, 404 for the rest."""

  def __init__(self) -> None:
    self.requests: list[httpx.Request] = []
    self.answers: dict[str, httpx.Response] = {}

  def handle(self, request: httpx.Request) -> httpx.Response:
    self.requests.append(request)
    url = str(request.url)
    if url == f"{KIVRA}/v1/auth":
      return answer({"access_token": "issued-token", "expires_in": 3600})
    return self.answers.get(url) or answer({"message": "no such thing"}, 404)


@pytest.fixture(autouse=True)
def sandboxes(monkeypatch: pytest.MonkeyPatch) -> Iterator[Sandboxes]:
  for name, value in CREDENTIALS.items():
    monkeypatch.setattr(settings, name, value)
  for name in ("KIVRA_ENVIRONMENT", "BILLO_ENVIRONMENT"):
    monkeypatch.setattr(settings, name, "")
  world = Sandboxes()
  monkeypatch.setattr(fetch_module, "_client", httpx.AsyncClient(transport=httpx.MockTransport(world.handle), timeout=None))
  providers.get_digital_mailbox_providers.cache_clear()
  yield world
  providers.get_digital_mailbox_providers.cache_clear()


@pytest.fixture
def without(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
  def clear(*names: str) -> None:
    for name in names:
      monkeypatch.setattr(settings, name, "")

  return clear


def probe(*args: str) -> Result:
  result = CliRunner().invoke(app, list(args))
  assert not any(secret in result.output for secret in SECRETS)
  return result


def refused(*args: str) -> str:
  result = probe(*args)
  assert (result.exit_code, result.stdout) == (1, "")
  return result.stderr.strip()


class TestKivraCompanies:
  def test_prints_the_key_of_the_sandbox_test_company_by_default(self, sandboxes: Sandboxes) -> None:
    sandboxes.answers[f"{KIVRA}/v3/partner/company?vat_number={VAT}"] = answer([{"key": "ck1", "vat_number": VAT}])
    result = probe("kivra-companies")
    assert (result.exit_code, result.stdout) == (0, f"company {ORG} has activated Fortknox: company_key ck1\n")

  def test_says_when_the_company_given_has_not_activated(self, sandboxes: Sandboxes) -> None:
    sandboxes.answers[f"{KIVRA}/v3/partner/company?vat_number=SE556677889901"] = answer([])
    assert probe("kivra-companies", "556677-8899").stdout == "company 556677-8899 has not activated Fortknox at Kivra\n"

  def test_needs_the_partner_client_and_the_onboarding_link(self, without: Callable[..., None], sandboxes: Sandboxes) -> None:
    without("KIVRA_ONBOARDING_URL")
    expected = "Set FORTKNOX_KIVRA_PARTNER_CLIENT_ID, FORTKNOX_KIVRA_PARTNER_CLIENT_SECRET and FORTKNOX_KIVRA_ONBOARDING_URL."
    assert refused("kivra-companies") == expected
    assert sandboxes.requests == []


class TestKivraInbox:
  def test_lists_the_contents_and_reads_the_first_twenty(self, sandboxes: Sandboxes) -> None:
    inbox = f"{KIVRA}/v3/partner/company/ck1/content"
    contents = [{"key": f"c{n}", "received_at": "2026-12-01T08:00:00Z"} for n in range(21)]
    contents[1] = {"key": "c1"}
    sandboxes.answers[inbox] = answer(contents)
    sandboxes.answers.update({f"{inbox}/c{n}": answer({"type": "letter"}) for n in range(1, 20)})
    sandboxes.answers[f"{inbox}/c0"] = answer({"type": "invoice", "subject": "Faktura 7"})

    lines = probe("kivra-inbox", "ck1").stdout.splitlines()

    assert lines[:3] == ["21 content item(s)", "c0  2026-12-01T08:00:00Z  invoice  Faktura 7  0 file(s)", "c1  -  other    0 file(s)"]
    assert len(lines) == 21

  def test_needs_a_company_key(self) -> None:
    assert refused("kivra-inbox") == "Usage: kivra-inbox <companyKey> (with the partner client set)."

  def test_prints_what_kivra_refused_and_exits_1(self) -> None:
    assert refused("kivra-inbox", "unknown") == "inbox listing answered 404: no such thing"


class TestKivraMatch:
  def test_twelve_digits_are_matched_as_a_person(self, sandboxes: Sandboxes) -> None:
    sandboxes.answers[f"{KIVRA}/v2/tenant/t1/usermatch/ssn"] = answer({"list": [PNR]})
    assert probe("kivra-match", "t1", f"{PNR[:8]}-{PNR[8:]}").stdout == "reachable\n"
    assert body_of(sandboxes.requests[-1]) == {"list": [PNR]}

  def test_ten_digits_are_matched_as_a_company(self, sandboxes: Sandboxes) -> None:
    sandboxes.answers[f"{KIVRA}/v2/tenant/t1/companymatch/vatnr"] = answer({"list": []})
    assert probe("kivra-match", "t1", ORG).stdout == "not reachable\n"
    assert body_of(sandboxes.requests[-1]) == {"list": [VAT]}

  def test_needs_both_arguments(self) -> None:
    assert refused("kivra-match", "t1").startswith("Usage: kivra-match <tenantKey> <orgnr|personnummer>")


class TestBillo:
  def test_the_partner_token_s_scope(self, sandboxes: Sandboxes) -> None:
    sandboxes.answers[f"{HOSTS['partner']}/v1/auth/token"] = answer({"accessToken": "issued-token", "expiresIn": 900, "scope": "mailbox.all"})
    assert probe("billo-token").stdout == 'partner token issued: scope "mailbox.all", expires in 900 s\n'
    assert sandboxes.requests[-1].headers["x-api-key"] == "billo-key"

  def test_the_sender_token_without_a_scope_or_lifetime(self, sandboxes: Sandboxes) -> None:
    sandboxes.answers[HOSTS["identity"]] = answer({"access_token": "issued-token"})
    assert probe("billo-sender-token").stdout == 'sender token issued: scope "", expires in ? s\n'
    assert sandboxes.requests[-1].content == b"grant_type=client_credentials&client_id=sender-id&client_secret=sender-secret"

  def test_each_needs_its_own_credentials(self, without: Callable[..., None]) -> None:
    without("BILLO_PARTNER_API_KEY")
    assert refused("billo-token") == "Set FORTKNOX_BILLO_PARTNER_API_KEY."
    without("BILLO_SENDER_CLIENT_ID")
    providers.get_digital_mailbox_providers.cache_clear()
    assert refused("billo-sender-token") == "Set FORTKNOX_BILLO_SENDER_CLIENT_ID and FORTKNOX_BILLO_SENDER_CLIENT_SECRET."


@pytest.mark.parametrize("provider", ["KIVRA", "BILLO"])
@pytest.mark.parametrize("args", [["kivra-companies"], ["kivra-inbox", "ck1"], ["kivra-match", "t1", ORG], ["billo-token"], ["billo-sender-token"]])
def test_no_probe_runs_while_either_provider_is_in_production(provider: str, args: list[str], sandboxes: Sandboxes, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, f"{provider}_ENVIRONMENT", "production")
  assert refused(*args) == "The probe runs against the sandboxes only."
  assert sandboxes.requests == []
