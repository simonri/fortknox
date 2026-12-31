"""Lens documents as lookup results (port of src/extensions/general/tic/__tests__/pick-company-name.test.ts and the lookup.ts halves of
lookup.test.ts and search.test.ts; the routes' halves are in test_tic_routes.py)."""

from datetime import UTC, datetime
from typing import Any

import pytest
from api.company_lookup.tic import extension, lookup, tic_client
from api.company_lookup.tic.lens_status import is_lens_document_ceased
from api.company_lookup.tic.tic_types import TICAPIError
from api.tests.banking.bank_feed_fakes import AsyncSpy
from api.tests.company_lookup.tic_harness import company_document

AB = "5560360793"


def unix(*day: int) -> int:
  return int(datetime(day[0], day[1], day[2], tzinfo=UTC).timestamp())


def name(value: str, kind: str) -> dict[str, str]:
  return {"nameOrIdentifier": value, "companyNamingType": kind}


class TestPickCompanyName:
  @pytest.mark.parametrize(
    ("names", "picked"),
    [
      ([name("Newest Brand", "particularName"), name("Older Brand", "particularName"), name("Firma AB", "legalName")], "Firma AB"),
      ([name("Brand", "particularName"), name("Firma AB", "name")], "Firma AB"),
      ([name("Old Firma AB", "name"), name("Firma AB", "legalName")], "Firma AB"),
      ([name("Brand", "particularName"), name("Something Else", "registeredName")], "Something Else"),
      ([name("Only Brand", "particularName")], "Only Brand"),
      ([], ""),
    ],
  )
  def test_picks_the_firma_and_not_a_newer_brand(self, names: list[dict[str, str]], picked: str) -> None:
    assert lookup.pick_company_name(names) == picked


class TestIsLensDocumentCeased:
  @pytest.mark.parametrize(
    ("document", "ceased"),
    [
      ({"isCeased": True, "activityStatus": "isNoLongerActive"}, True),
      ({"isCeased": False, "activityStatus": "isNoLongerActive"}, True),
      # A sole trader restarted under a registration struck off years ago.
      ({"isCeased": True, "activityStatus": "isActive"}, False),
      ({"isCeased": True, "activityStatus": "unknown"}, True),
      ({"isCeased": True}, True),
      ({}, False),
    ],
  )
  def test_the_current_state_wins(self, document: dict[str, Any], ceased: bool) -> None:
    assert is_lens_document_ceased(document) is ceased
    assert lookup.map_document_to_lookup_result({**company_document(), "isCeased": None, "activityStatus": None, **document})["isCeased"] is ceased


def mapped(**overrides: Any) -> dict[str, Any]:
  return lookup.map_document_to_lookup_result(company_document(**overrides))


class TestMapDocumentToLookupResult:
  def test_maps_the_search_document_alone(self) -> None:
    assert mapped() == {
      "companyName": "Test AB",
      "isCeased": False,
      "address": {"street": "Storgatan 1", "postalCode": "111 22", "city": "Stockholm"},
      "registration": {"fTax": True, "vat": True},
      "bankAccounts": [{"type": "bankgiro", "accountNumber": "1234567", "bic": None}],
      "email": "info@test.se",
      "phone": "08-1234567",
      "sniCodes": [{"code": "62010", "name": "Dataprogrammering"}],
      "fiscalYear": {"startMonthDay": "01-01", "endMonthDay": "12-31"},
      "legalEntityType": "AB",
      # Milliseconds: fed seconds, `new Date()` rendered a 2026 registration as 1970-01-21.
      "registrationDate": unix(2026, 2, 2) * 1000,
    }

  def test_a_missing_registration_date_is_none(self) -> None:
    assert mapped(registrationDate=None)["registrationDate"] is None

  @pytest.mark.parametrize(
    ("summary", "fiscal_year"),
    [
      ({"periodStart": unix(2024, 7, 1), "periodEnd": unix(2025, 6, 30)}, {"startMonthDay": "07-01", "endMonthDay": "06-30"}),
      ({"periodStart": unix(2024, 7, 1)}, None),
      (None, None),
    ],
  )
  def test_derives_the_fiscal_year_from_the_last_closed_period(self, summary: Any, fiscal_year: Any) -> None:
    assert mapped(mostRecentFinancialSummary=summary)["fiscalYear"] == fiscal_year

  def test_keeps_only_bankgiros_and_writes_their_numbers_as_text(self) -> None:
    accounts = [
      {"accountNumber": 1234567, "bankAccountType": "bankgiro"},
      {"accountNumber": "SE45 5000", "bankAccountType": "iban"},
      {"bankAccountType": "bankgiro"},
    ]
    assert mapped(bankAccounts=accounts)["bankAccounts"] == [{"type": "bankgiro", "accountNumber": "1234567", "bic": None}]

  def test_falls_back_to_the_e164_number(self) -> None:
    assert mapped(phoneNumbers=[{"e164PhoneNumber": "+4681234567"}])["phone"] == "+4681234567"

  def test_survives_missing_fields(self) -> None:
    document = {"registrationNumber": AB, "names": [name("Test AB", "legalName")]}
    assert lookup.map_document_to_lookup_result(document) == {
      "companyName": "Test AB",
      "isCeased": False,
      "address": None,
      "registration": {"fTax": False, "vat": False},
      "bankAccounts": [],
      "email": None,
      "phone": None,
      "sniCodes": [],
      "fiscalYear": None,
      "legalEntityType": None,
      "registrationDate": None,
    }


@pytest.fixture
def by_number(monkeypatch: pytest.MonkeyPatch) -> AsyncSpy:
  spy = AsyncSpy()
  monkeypatch.setattr(tic_client, "search_company_by_org_number", spy)
  return spy


@pytest.mark.asyncio
class TestTheServiceForCore:
  async def test_answers_the_company_charged_as_core_asked(self, by_number: AsyncSpy) -> None:
    by_number.answer = company_document()
    answer = await extension.lookup_company(AB, {"purpose": "mcp_lookup", "subject": "user-1"})
    assert (answer["status"], answer["result"]["companyName"]) == ("found", "Test AB")
    assert by_number.calls == [((AB,), {"purpose": "mcp_lookup", "subject": "user-1"})]

  async def test_answers_a_miss_and_charges_an_unknown_purpose_to_other(self, by_number: AsyncSpy) -> None:
    assert await extension.lookup_company(AB, {"purpose": "everything", "subject": 42}) == {"status": "not_found"}
    assert by_number.calls == [((AB,), {"purpose": "other", "subject": None})]

  @pytest.mark.parametrize(
    ("code", "reason"),
    [("NOT_CONFIGURED", "not_configured"), ("RATE_LIMIT_EXCEEDED", "rate_limited"), ("TIMEOUT", "timeout"), (None, "registry_error")],
  )
  async def test_answers_tics_failure_as_unavailable(self, by_number: AsyncSpy, code: str | None, reason: str) -> None:
    by_number.answer = TICAPIError("TIC failed", 503, code)
    assert await extension.lookup_company(AB) == {"status": "unavailable", "reason": reason}

  async def test_lets_an_error_that_is_not_the_registers_through(self, by_number: AsyncSpy) -> None:
    by_number.answer = TypeError("boom")
    with pytest.raises(TypeError, match="boom"):
      await extension.lookup_company(AB)


@pytest.fixture
def by_name(monkeypatch: pytest.MonkeyPatch) -> AsyncSpy:
  spy = AsyncSpy([])
  monkeypatch.setattr(tic_client, "search_companies_by_name", spy)
  return spy


@pytest.mark.asyncio
class TestSearchCompaniesForLookup:
  async def numbers(self) -> list[str]:
    return [hit["orgNumber"] for hit in await lookup.search_companies_for_lookup("Testbrand")]

  async def test_maps_each_document_to_a_hit(self, by_name: AsyncSpy) -> None:
    by_name.answer = [company_document(registrationNumber="556036-0793")]
    ((hit),) = await lookup.search_companies_for_lookup("Testbrand", purpose="onboarding_lookup")
    assert (hit["orgNumber"], hit["result"]) == (AB, mapped())
    assert by_name.calls == [(("Testbrand", 5), {"purpose": "onboarding_lookup", "subject": None})]

  async def test_sinks_ceased_companies_without_reordering_otherwise(self, by_name: AsyncSpy) -> None:
    ceased = {"isCeased": True, "activityStatus": "isNoLongerActive"}
    by_name.answer = [
      company_document(registrationNumber="5560000019", **ceased),
      company_document(registrationNumber="5560000027"),
      company_document(registrationNumber="5560000035", **ceased),
      company_document(registrationNumber="5560000043"),
    ]
    assert await self.numbers() == ["5560000027", "5560000043", "5560000019", "5560000035"]

  async def test_reduces_a_sole_traders_number_and_drops_an_invalid_one(self, by_name: AsyncSpy) -> None:
    by_name.answer = [company_document(registrationNumber=n) for n in ("2002010112360001", "5560000000", "5560000027")]
    assert await self.numbers() == ["0201011236", "5560000027"]


class TestLensRegistrationToOrgNumber:
  @pytest.mark.parametrize(
    ("registration_number", "org_number"),
    [
      (AB, AB),
      ("556036-0793", AB),
      ("165560360793", AB),
      ("2002010112360001", "0201011236"),
      ("1980010112310001", "8001011231"),
      # A VAT-number shape, a wrong check digit, nothing and garbage.
      ("556036079301", None),
      ("5560360794", None),
      ("", None),
      ("abc", None),
    ],
  )
  def test_reads_a_valid_number_or_nothing(self, registration_number: str, org_number: str | None) -> None:
    assert lookup.lens_registration_to_org_number(registration_number) == org_number
