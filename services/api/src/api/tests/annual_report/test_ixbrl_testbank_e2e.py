"""Manual end to end run against Bolagsverket's testbänk (static test data) (src/lib/bokslut/ixbrl/__tests__/testbank-e2e.manual.test.ts).
Skipped unless BOLAGSVERKET_TESTBANK_E2E=1: it needs the firewall opening for our public IP (ordered via api@bolagsverket.se).

  BOLAGSVERKET_TESTBANK_E2E=1 FORTKNOX_ENV=testing uv run python -m pytest src/api/tests/annual_report/test_ixbrl_testbank_e2e.py -s

kontrollera in the static test environment does not validate the file: it answers 200 with the same fixed utfall for any input, our
document, an empty string or text that is not XML (Accounted, 2026-11-23). That utfall is one warning, kod 1020 "Företagsnamnet saknas i
åsredovisningen", although the document tags ForetagetsNamn. A pass here proves the token and transport flow, not the document; Arelle
against the taxonomy does that."""

import base64
import os
from collections.abc import Iterator

import httpx
import pytest
from api.tests.annual_report.ixbrl_inputs import generate, make_input

pytestmark = pytest.mark.skipif(os.environ.get("BOLAGSVERKET_TESTBANK_E2E") != "1", reason="manual: BOLAGSVERKET_TESTBANK_E2E=1")

# The static test environment only accepts these (ANSLUTNINGSANVISNING §3.1). The personnummer must pass Luhn: the guide's 190001010106
# does not, 190001010107 does and is accepted.
PNR = "190001010107"
ORG_NUMBER = "1234567890"


@pytest.fixture
def testbank() -> Iterator[httpx.Client]:
  with httpx.Client(base_url="https://api-accept2.bolagsverket.se/testapi", timeout=120) as client:
    yield client


def test_grunduppgifter_returns_the_static_test_company(testbank: httpx.Client) -> None:
  response = testbank.get(f"/hamta-arsredovisningsinformation/v1.4/grunduppgifter/{ORG_NUMBER}")
  assert response.status_code == 200
  company = response.json()
  assert company["orgnr"] == ORG_NUMBER
  assert company["namn"]


def test_kontrollera_accepts_the_generated_k2_document(testbank: httpx.Client) -> None:
  ixbrl = make_input()
  ixbrl["company"] |= {"org_number": "123456-7890", "name": "Aktiebolaget Specifik Konsult"}
  xhtml = generate(ixbrl)["xhtml"]
  filing = "/lamna-in-arsredovisning/v2.1"
  token = testbank.post(f"{filing}/skapa-inlamningtoken/", json={"pnr": PNR, "orgnr": ORG_NUMBER})
  assert token.status_code == 200
  handling = {"fil": base64.b64encode(xhtml.encode()).decode(), "typ": "arsredovisning_komplett"}
  checked = testbank.post(f"{filing}/kontrollera/{token.json()['token']}", json={"handling": handling})
  # kontrollera answers 200 for an invalid document too: the outcome is in utfall.
  assert checked.status_code == 200
  assert [each for each in checked.json()["utfall"] if each["typ"] == "error"] == []
