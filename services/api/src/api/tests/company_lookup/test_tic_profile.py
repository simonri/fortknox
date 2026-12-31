"""The fetchCompanyProfile service (port of src/extensions/general/tic/__tests__/profile.test.ts)."""

from typing import Any

import pytest
from api.company_lookup.tic import extension, tic_client
from api.tests.banking.bank_feed_fakes import AsyncSpy
from api.tests.company_lookup.tic_harness import company_document

pytestmark = pytest.mark.asyncio

SPENT = RuntimeError("TIC call budget exhausted (total)")
DETAILS = {
  "get_company_documents": [
    {
      "id": "FRF_abc123",
      "type": "annualReport",
      "financialReportMetadata": {
        "arrivalDate": "2024-06-15",
        "registrationDate": "2024-07-01",
        "periodStart": "2023-01-01",
        "periodEnd": "2023-12-31",
        "isInterimReport": False,
        "isConsolidatedAccounts": False,
        "auditor": "Jane Auditor",
        "auditorFullName": "Jane Auditor (FAR)",
        "auditCompanyName": "Big Audit AB",
      },
    },
    {"id": "FRF_def456", "type": "annualReport", "financialReportMetadata": {"periodEnd": "2022-12-31"}},
    {"id": "FRF_xyz999", "type": "minutes", "financialReportMetadata": {}},
  ],
  "get_fiscal_years": [
    {"startMonthDay": "07-01", "endMonthDay": "06-30", "startEndDescription": "Jul-Jun", "lastUpdatedAtUtc": "2020-01-01T00:00:00Z"},
    {"startMonthDay": "01-01", "endMonthDay": "12-31", "startEndDescription": "Jan-Dec", "lastUpdatedAtUtc": "2024-06-01T00:00:00Z"},
    {"startMonthDay": "01-01", "endMonthDay": "12-31", "startEndDescription": "Jan-Dec", "lastUpdatedAtUtc": "2019-06-01T00:00:00Z"},
    {"startMonthDay": None, "endMonthDay": None, "lastUpdatedAtUtc": "2025-06-01T00:00:00Z"},
  ],
  "get_payrolls": {
    "payroll2": [
      {"periodEnd": "2022-12-31", "numberOfEmployees": 10},
      {
        "companyPayroll2Id": 1,
        "periodStart": "2023-01-01",
        "periodEnd": "2023-12-31",
        "numberOfEmployees": 12,
        "sumPayrollTax": 250_000,
        "calculatedPersonnelCosts": 6_000_000,
        "personnelCostsInAnnualReport": 5_950_000,
        "deviation": 0.008,
        "numberOfLateFeesForPeriod": 0,
      },
    ],
    "payrolls": [],
  },
  "get_representatives": {
    "representativeInformation": [
      {"numberOfBoardMembers": 9, "lastUpdatedAtUtc": "2020-06-01T00:00:00Z"},
      {"numberOfBoardMembers": 3, "numberOfDeputyBoardMembers": 1, "hasVacancy": False, "lastUpdatedAtUtc": "2024-06-01T00:00:00Z"},
    ],
    "representatives": [
      {
        "positionType": "boardMember",
        "positionStart": "2020-06-01T00:00:00Z",
        "positionEnd": "2021-12-31T00:00:00Z",
        "roleByPersonName": "Old Member",
      },
      {"positionType": "auditor", "positionStart": "2021-01-01T00:00:00Z", "positionEnd": "2999-01-01T00:00:00Z", "roleByPersonName": "Bo Berg"},
      {
        "positionType": "ceo",
        "positionDescription": "Verkställande direktör",
        "positionStart": "2022-01-01T00:00:00Z",
        "positionEnd": None,
        "roleByPersonName": "Anna Andersson",
        "roleByPersonalIdentityNumber": "198201022343",
      },
    ],
  },
  "get_company_status": [
    {"companyStatusDescription": {"code": "old", "name_EN": "Dormant"}, "statusDate": "2019-01-01T00:00:00Z", "statusColor": "mauve"},
    {
      "companyStatusDescription": {"code": "isActive", "name_SE": "Aktivt", "isCeased": False},
      "statusDate": "2023-01-01T00:00:00Z",
      "statusColor": "green",
    },
  ],
  "get_beneficial_owners": [
    {"notificationDate": "2018-01-01", "bolagsverket_BeneficialOwner": [{"firstName": "Old", "lastName": "Owner"}]},
    {
      "notificationDate": "2023-02-01",
      "fromDate": "2023-01-15",
      "bolagsverket_BeneficialOwner": [
        {"firstName": " Anna ", "middleName": None, "lastName": "Andersson", "extentCode": "OVER_75", "personalIdentityNumber": "198201022343"},
        {"fallbackName": "Trust X"},
        {"firstName": " "},
      ],
    },
  ],
}


class Tic:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.search = AsyncSpy(company_document(registrationDate=946_684_800, mostRecentPurpose="Software development"))
    monkeypatch.setattr(tic_client, "search_company_by_org_number", self.search)
    self.details = {name: AsyncSpy(answer) for name, answer in DETAILS.items()}
    for name, spy in self.details.items():
      monkeypatch.setattr(tic_client, name, spy)

  def every_detail(self, answer: Any) -> None:
    for spy in self.details.values():
      spy.answer = answer

  async def profile(self, **document: Any) -> dict[str, Any]:
    self.search.answer = {**self.search.answer, **document}
    profile = await extension.fetch_company_profile("556036-0793")
    assert profile is not None
    return profile


@pytest.fixture
def tic(monkeypatch: pytest.MonkeyPatch) -> Tic:
  return Tic(monkeypatch)


async def test_is_the_service_core_looks_up() -> None:
  assert (extension.tic_extension.services or {})["fetchCompanyProfile"] is extension.fetch_company_profile


async def test_the_search_document_part(tic: Tic) -> None:
  profile = await tic.profile(
    isRegisteredForPayroll=False,
    cSector={"categoryCode": 1, "categoryCodeDescription": "Privat sektor"},
    cNbrEmployeesInterval={"categoryCode": 3, "categoryCodeDescription": "10-49"},
    cTurnoverInterval={"categoryCode": 5, "categoryCodeDescription": "10-50 MSEK"},
    mostRecentSignatory={"signatureDescription": " Firman tecknas av styrelsen. "},
  )
  expected = {
    "companyId": 42,
    "orgNumber": "5560360793",
    "companyName": "Test AB",
    "legalEntityType": "AB",
    "registrationDate": 946_684_800_000,
    "activityStatus": "isActive",
    "purpose": "Software development",
    "address": {"street": "Storgatan 1", "postalCode": "111 22", "city": "Stockholm"},
    "registration": {"fTax": True, "vat": True, "payroll": False},
    "sector": {"code": 1, "description": "Privat sektor"},
    "employeeRange": "10-49",
    "turnoverRange": "10-50 MSEK",
    "email": "info@test.se",
    "phone": "08-1234567",
    "sniCodes": [{"code": "62010", "name": "Dataprogrammering"}],
    "bankAccounts": [{"type": "bankgiro", "accountNumber": "1234567", "bic": None}],
    "signatory": [{"description": "Firman tecknas av styrelsen."}],
    "incompleteSections": [],
  }
  assert {key: profile[key] for key in expected} == expected
  assert profile["fetchedAt"].endswith("Z") and len(profile["fetchedAt"]) == 24


async def test_answers_none_when_tic_has_no_such_company(tic: Tic) -> None:
  tic.search.answer = None
  assert await extension.fetch_company_profile("000000-0000") is None
  assert tic.details["get_payrolls"].calls == []


@pytest.mark.parametrize(("status", "answered"), [("isNoLongerActive", "ceased"), ("isActive", "isActive")])
async def test_a_stale_ceased_flag_does_not_make_an_active_firm_ceased(tic: Tic, status: str, answered: str) -> None:
  assert (await tic.profile(isCeased=True, activityStatus=status))["activityStatus"] == answered


@pytest.mark.parametrize(
  ("summary", "financials"),
  [
    (
      {
        "periodStart": 1_672_531_200_000,
        "periodEnd": 1_704_067_200_000,
        "isAudited": True,
        "rs_NetSalesK": 15000,
        "rs_OperatingProfitOrLossK": 2500,
        "bs_TotalAssetsK": 8000,
        "fn_NumberOfEmployees": 12,
        "km_OperatingMargin": 16.7,
        "km_NetProfitMargin": 12.3,
        "km_EquityAssetsRatio": 45.2,
      },
      {
        "periodStart": 1_672_531_200_000,
        "periodEnd": 1_704_067_200_000,
        "netSalesK": 15000,
        "operatingProfitK": 2500,
        "totalAssetsK": 8000,
        "numberOfEmployees": 12,
        "operatingMargin": 16.7,
        "netProfitMargin": 12.3,
        "equityAssetsRatio": 45.2,
      },
    ),
    (None, None),
  ],
)
async def test_the_financial_summary(tic: Tic, summary: Any, financials: Any) -> None:
  assert (await tic.profile(mostRecentFinancialSummary=summary))["financials"] == financials


async def test_only_annual_reports_are_financial_reports(tic: Tic) -> None:
  profile = await tic.profile()
  assert profile["financialReportsComplete"] is True
  assert profile["financialReports"] == [
    {
      "title": "Årsredovisning",
      "arrivalDate": "2024-06-15",
      "registrationDate": "2024-07-01",
      "periodStart": "2023-01-01",
      "periodEnd": "2023-12-31",
      "isInterimReport": False,
      "isConsolidatedAccounts": False,
      "isAudited": True,
      "auditOpinion": "Jane Auditor (FAR)",
    },
    # Without an auditor nothing is claimed about an audit.
    {"title": "Årsredovisning", "periodEnd": "2022-12-31"},
  ]


async def test_the_detail_sections(tic: Tic) -> None:
  profile = await tic.profile()
  calendar_year = {"startMonthDay": "01-01", "endMonthDay": "12-31", "description": "Jan-Dec"}
  assert profile["fiscalYear"] == calendar_year
  assert profile["fiscalYearHistory"] == [calendar_year, {"startMonthDay": "07-01", "endMonthDay": "06-30", "description": "Jul-Jun"}]
  assert profile["board"] == {
    "numberOfBoardMembers": 3,
    "numberOfDeputyBoardMembers": 1,
    "hasVacancy": False,
    "missingCEODate": None,
    "missingAuditor": None,
    "lastChangeDate": None,
  }
  # Ended positions are left out, and no personnummer reaches the stored profile.
  assert [r["name"] for r in profile["representatives"]] == ["Anna Andersson", "Bo Berg"]
  assert profile["representatives"][0] == {
    "name": "Anna Andersson",
    "positionType": "ceo",
    "positionDescription": "Verkställande direktör",
    "positionStart": "2022-01-01T00:00:00Z",
    "positionEnd": None,
  }
  assert "198201022343" not in repr(profile)
  assert [p["periodEnd"] for p in profile["payrolls"]] == ["2023-12-31", "2022-12-31"]
  assert (profile["payrolls"][0]["numberOfEmployees"], profile["payrolls"][0]["sumPayrollTax"], profile["payrolls"][0]["deviation"]) == (12, 250_000, 0.008)
  assert profile["statuses"] == [
    {"code": "isActive", "description": "Aktivt", "color": "green", "statusDate": "2023-01-01T00:00:00Z", "isCeased": False},
    {"code": "old", "description": "Dormant", "color": None, "statusDate": "2019-01-01T00:00:00Z", "isCeased": None},
  ]
  owner = {"extentDescription": None, "citizenshipCountryCode": None, "countryOfResidenceCode": None, "registeredAt": "2023-01-15"}
  assert profile["beneficialOwners"] == [
    {"name": "Anna Andersson", "extentCode": "OVER_75", **owner},
    {"name": "Trust X", "extentCode": None, **owner},
  ]


EMPTY_DETAILS = {
  "financialReports": [],
  "financialReportsComplete": False,
  "fiscalYear": None,
  "fiscalYearHistory": [],
  "payrolls": [],
  "board": None,
  "representatives": [],
  "statuses": [],
  "beneficialOwners": [],
}


async def test_failed_details_leave_their_sections_empty_and_named(tic: Tic) -> None:
  tic.every_detail(RuntimeError("timeout"))
  profile = await tic.profile()
  assert {key: profile[key] for key in EMPTY_DETAILS} == EMPTY_DETAILS
  assert profile["incompleteSections"] == list(EMPTY_DETAILS)
  # What the search document carries survives.
  assert (profile["companyName"], profile["email"], profile["purpose"]) == ("Test AB", "info@test.se", "Software development")


async def test_names_only_the_sections_whose_call_failed(tic: Tic) -> None:
  tic.details["get_representatives"].answer = SPENT
  tic.details["get_company_status"].answer = SPENT
  profile = await tic.profile()
  assert profile["incompleteSections"] == ["board", "representatives", "statuses"]
  assert profile["fiscalYear"] is not None


async def test_a_minimal_document_and_details_that_answered_nothing(tic: Tic) -> None:
  tic.search.answer = {
    "companyId": 99,
    "registrationNumber": "1234567890",
    "names": [{"nameOrIdentifier": "Minimal AB", "companyNamingType": "name"}],
    "legalEntityType": "AB",
    "registrationDate": 0,
  }
  tic.every_detail(None)
  profile = await tic.profile()
  expected = {
    "companyName": "Minimal AB",
    "registrationDate": 0,
    "activityStatus": None,
    "address": None,
    "registration": {"fTax": False, "vat": False, "payroll": False},
    "sector": None,
    "employeeRange": None,
    "turnoverRange": None,
    "financials": None,
    "signatory": [],
    # An answer of "nothing" is a complete answer, not a failure.
    "incompleteSections": [],
    **EMPTY_DETAILS,
  }
  assert {key: profile[key] for key in expected} == expected


@pytest.mark.parametrize(("opts", "charged"), [({"purpose": "composer"}, "composer"), ({"purpose": "scrape"}, "other"), (None, "profile"), ({}, "profile")])
async def test_what_the_calls_are_charged_to(tic: Tic, opts: dict[str, Any] | None, charged: str) -> None:
  await extension.fetch_company_profile("556036-0793", opts)
  assert [kwargs for spy in (tic.search, *tic.details.values()) for _, kwargs in spy.calls] == [{"purpose": charged}] * 7
