"""Port of src/extensions/general/arcim-migration/lib/__tests__/sie-fetcher.test.ts. The real provider clients run, over a
transport that answers by URL. The three cases on the default window and the six-year limit are here too: import_export.api.02
ported the rules without them."""

import base64
import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from api.auth import rate_limit_http
from api.common import fetch as fetch_module
from api.common.dates import stockholm_year_month
from api.migration_providers import provider_retry
from api.migration_providers.provider_catalog import provider_supports_sie
from api.migration_providers.sie_fetcher import MAX_SELECTED_FISCAL_YEARS, FiscalYearSelectionError, fetch_provider_sie_files, get_allowed_fiscal_years

CY = stockholm_year_month()["year"]
UTF8_SIE = '#FLAGGA 0\n#KONTO 1930 "Företagskonto"\n'
EXPORT = "/sie/4?financialyear="

type Answer = Callable[[], httpx.Response]


class Wire:
  """What the provider answers, by a part of the URL; the first route that matches."""

  def __init__(self) -> None:
    self.requests: list[httpx.Request] = []
    self.routes: list[tuple[str, Answer]] = []

  def answer(self, *routes: tuple[str, Answer]) -> None:
    self.routes = list(routes)

  def __call__(self, request: httpx.Request) -> httpx.Response:
    self.requests.append(request)
    url = str(request.url)
    return next((answer() for part, answer in self.routes if part in url), httpx.Response(404, text=f"no answer for {url}"))

  def urls(self, part: str) -> list[str]:
    return [url for request in self.requests if part in (url := str(request.url))]


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> Wire:
  wire = Wire()
  monkeypatch.setattr(rate_limit_http, "get_redis", lambda: None)
  monkeypatch.setattr(fetch_module, "_client", httpx.AsyncClient(transport=httpx.MockTransport(wire), timeout=None))

  async def no_wait(_ms: float) -> None:
    return None

  monkeypatch.setattr(provider_retry, "wait_in_execution_budget", no_wait)
  return wire


def answers(body: Any) -> Answer:
  return lambda: httpx.Response(200, json=body)


def refuses(status: int, text: str) -> Answer:
  return lambda: httpx.Response(status, text=text)


def cp437_sie(label: object) -> bytes:
  return f'#FLAGGA 0\n#KONTO 1930 "Företagskonto {label}"\n'.encode("cp437")


def file(data: bytes) -> Answer:
  return lambda: httpx.Response(200, content=data, headers={"Content-Type": "application/octet-stream"})


def year(start: int, *, default: bool, first: str = "01-01", ends: int | None = None) -> dict[str, Any]:
  return {"year": start, "fromDate": f"{start}-{first}", "toDate": f"{ends or start}-12-31", "inDefaultSelection": default}


def fiscal_years(result: Any) -> list[int]:
  return [fetched["fiscalYear"] for fetched in result["files"]]


class TestDefaultSelection:
  def test_is_the_current_year_and_the_two_before_it(self) -> None:
    assert get_allowed_fiscal_years(datetime(2031, 6, 15, tzinfo=UTC)) == [2029, 2030, 2031]

  def test_rolls_with_the_swedish_year(self) -> None:
    assert get_allowed_fiscal_years(datetime(2026, 12, 31, 23, 30, tzinfo=UTC)) == [2025, 2026, 2027]

  def test_counts_from_today(self) -> None:
    assert get_allowed_fiscal_years() == [CY - 2, CY - 1, CY]

  def test_bounds_a_selection_to_six_exports_of_48_seconds_each(self) -> None:
    worst = 3 * 15 + 1 + 2
    assert MAX_SELECTED_FISCAL_YEARS == 6
    assert MAX_SELECTED_FISCAL_YEARS * worst < 300 < (MAX_SELECTED_FISCAL_YEARS + 1) * worst


def test_provider_supports_sie() -> None:
  assert [provider_supports_sie(p) for p in ("fortnox", "briox", "bjornlunden", "wint", "visma", "bokio")] == [True, True, True, True, False, False]


@pytest.mark.asyncio
async def test_refuses_a_provider_without_sie() -> None:
  with pytest.raises(ValueError, match="does not support SIE over API"):
    await fetch_provider_sie_files("visma", "t", None)


@pytest.mark.asyncio
class TestBriox:
  YEARS = (
    "/financialyear",
    answers({"data": {"financialyears": [{"id": str(11 - ago), "fromdate": f"{CY - ago}-01-01", "todate": f"{CY - ago}-12-31"} for ago in (3, 2, 1)]}}),
  )

  async def test_fetches_one_decoded_file_per_year_of_the_window(self, wire: Wire) -> None:
    wire.answer(self.YEARS, ("/sie/9/4", file(cp437_sie(CY - 2))), ("/sie/10/4", file(cp437_sie(CY - 1))))
    result = await fetch_provider_sie_files("briox", "token", None)
    assert fiscal_years(result) == [CY - 2, CY - 1]
    assert result["failedYears"] == []
    left_out = year(CY - 3, default=False)
    assert result["sourceYears"] == [left_out, year(CY - 2, default=True), year(CY - 1, default=True)]
    assert result["omittedYears"] == [left_out]
    assert [f"Företagskonto {CY - ago}" in fetched["rawContent"] for ago, fetched in zip((2, 1), result["files"], strict=True)] == [True, True]
    assert not wire.urls("/sie/8/4")

  async def test_fetches_only_the_newest_year_when_asked(self, wire: Wire) -> None:
    wire.answer(self.YEARS, ("/sie/10/4", file(cp437_sie(CY - 1))))
    result = await fetch_provider_sie_files("briox", "token", None, latest_only=True)
    assert fiscal_years(result) == [CY - 1]
    assert [source["year"] for source in result["sourceYears"]] == [CY - 3, CY - 2, CY - 1]
    assert len(wire.urls("/sie/")) == 1

  async def test_reports_a_year_whose_export_fails_and_keeps_the_others(self, wire: Wire) -> None:
    wire.answer(self.YEARS, ("/sie/9/4", refuses(404, "gone")), ("/sie/10/4", file(cp437_sie(CY - 1))))
    result = await fetch_provider_sie_files("briox", "token", None)
    assert fiscal_years(result) == [CY - 1]
    [failed] = result["failedYears"]
    assert "404" in failed.pop("error")
    assert failed == {"year": CY - 2, "code": "PROVIDER_SIE_FETCH_FAILED"}

  async def test_reports_an_empty_export(self, wire: Wire) -> None:
    wire.answer(self.YEARS, ("/sie/9/4", file(b"")), ("/sie/10/4", file(cp437_sie(CY - 1))))
    result = await fetch_provider_sie_files("briox", "token", None)
    assert result["failedYears"] == [{"year": CY - 2, "error": "Provider returned an empty SIE export", "code": "PROVIDER_SIE_FETCH_FAILED"}]

  async def test_reads_a_refused_export_as_a_closed_ledger(self, wire: Wire) -> None:
    """Briox says no more than 403: only the year list that came back first tells it from a dead token."""
    wire.answer(self.YEARS, ("/sie/", refuses(403, "forbidden")))
    result = await fetch_provider_sie_files("briox", "token", None)
    assert result["files"] == []
    assert all("403" in failed.pop("error") for failed in result["failedYears"])
    assert result["failedYears"] == [{"year": CY - ago, "code": "PROVIDER_RESOURCE_FORBIDDEN", "reason": "permission"} for ago in (2, 1)]


@pytest.mark.asyncio
class TestFortnox:
  YEARS = (
    "/financialyears",
    answers(
      {
        "FinancialYears": [
          # A broken first year, listed first as Fortnox does.
          {"Id": 4, "FromDate": f"{CY - 4}-09-01", "ToDate": f"{CY - 3}-12-31"},
          {"Id": 5, "FromDate": f"{CY - 2}-01-01", "ToDate": f"{CY - 2}-12-31"},
          {"Id": 6, "FromDate": f"{CY - 1}-01-01", "ToDate": f"{CY - 1}-12-31"},
        ]
      }
    ),
  )
  BROKEN = year(CY - 4, default=False, first="09-01", ends=CY - 3)

  async def test_fetches_by_the_years_id_and_reads_utf8(self, wire: Wire) -> None:
    wire.answer(self.YEARS, (EXPORT, file(UTF8_SIE.encode())))
    result = await fetch_provider_sie_files("fortnox", "token", None)
    assert result["files"] == [{"fiscalYear": CY - 2, "rawContent": UTF8_SIE}, {"fiscalYear": CY - 1, "rawContent": UTF8_SIE}]
    assert result["failedYears"] == []
    assert [url.rpartition("=")[2] for url in wire.urls("/sie/4")] == ["5", "6"]

  async def test_names_the_broken_year_outside_the_selection_with_fortnoxs_own_bounds(self, wire: Wire) -> None:
    wire.answer(self.YEARS, (EXPORT, file(UTF8_SIE.encode())))
    result = await fetch_provider_sie_files("fortnox", "token", None)
    assert result["sourceYears"][0] == self.BROKEN
    assert [source["inDefaultSelection"] for source in result["sourceYears"]] == [False, True, True]
    assert result["omittedYears"] == [self.BROKEN]
    assert len(wire.urls("/financialyears")) == 1
    assert not wire.urls("financialyear=4")

  async def test_refuses_an_unknown_year_before_any_export(self, wire: Wire) -> None:
    wire.answer(self.YEARS, (EXPORT, file(UTF8_SIE.encode())))
    with pytest.raises(FiscalYearSelectionError) as refused:
      await fetch_provider_sie_files("fortnox", "token", None, years=[CY - 1, CY - 9])
    assert refused.value.unknown_years == [CY - 9]
    assert (len(wire.urls("/financialyears")), len(wire.urls("/sie/4"))) == (1, 0)

  async def test_fetches_exactly_the_ticked_years_oldest_first(self, wire: Wire) -> None:
    wire.answer(self.YEARS, (EXPORT, file(UTF8_SIE.encode())))
    result = await fetch_provider_sie_files("fortnox", "token", None, years=[CY - 1, CY - 4])
    assert fiscal_years(result) == [CY - 4, CY - 1]
    assert [url.rpartition("=")[2] for url in wire.urls("/sie/4")] == ["4", "6"]
    assert result["omittedYears"] == [year(CY - 2, default=True)]

  async def test_reads_cp437(self, wire: Wire) -> None:
    wire.answer(self.YEARS, (EXPORT, file(cp437_sie(CY - 1))))
    result = await fetch_provider_sie_files("fortnox", "token", None)
    assert len(result["files"]) == 2
    assert result["files"][1]["rawContent"] == f'#FLAGGA 0\n#KONTO 1930 "Företagskonto {CY - 1}"\n'

  async def test_names_a_missing_licence(self, wire: Wire) -> None:
    refusal = {"ErrorInformation": {"error": 1, "message": "Det finns ingen aktiv licens för önskat scope.", "code": 2001101}}
    wire.answer(self.YEARS, (EXPORT, refuses(400, json.dumps(refusal))))
    result = await fetch_provider_sie_files("fortnox", "token", None)
    assert result["files"] == []
    assert [(failed["year"], failed["code"], failed.get("reason")) for failed in result["failedYears"]] == [
      (CY - ago, "PROVIDER_RESOURCE_FORBIDDEN", "license") for ago in (2, 1)
    ]


@pytest.mark.asyncio
class TestBjornLunden:
  EXPORTED = f"/sie/export/{CY - 1}-01-01/{CY - 1}-12-31"

  @staticmethod
  def years(*ago: int) -> tuple[str, Answer]:
    return "/financialyear", answers([{"entityId": n, "id": f"{CY - n}01", "fromDate": f"{CY - n}-01-01", "toDate": f"{CY - n}-12-31"} for n in ago])

  async def test_needs_the_companys_user_key(self) -> None:
    with pytest.raises(ValueError, match="User-Key"):
      await fetch_provider_sie_files("bjornlunden", "t", None)

  async def test_fetches_by_date_with_the_user_key(self, wire: Wire) -> None:
    wire.answer((self.EXPORTED, file(cp437_sie(CY - 1))), self.years(5, 1))
    result = await fetch_provider_sie_files("bjornlunden", "token", "user-key-guid")
    assert fiscal_years(result) == [CY - 1]
    assert f"Företagskonto {CY - 1}" in result["files"][0]["rawContent"]
    assert result["omittedYears"] == [year(CY - 5, default=False)]
    [export] = [request for request in wire.requests if "/sie/export/" in str(request.url)]
    assert (export.headers["User-Key"], export.headers["Authorization"]) == ("user-key-guid", "Bearer token")

  async def test_reads_the_base64_string_the_swagger_declares(self, wire: Wire) -> None:
    wire.answer((self.EXPORTED, answers(base64.b64encode(cp437_sie(CY - 1)).decode())), self.years(1))
    result = await fetch_provider_sie_files("bjornlunden", "token", "user-key-guid")
    assert [fetched["rawContent"] for fetched in result["files"]] == [f'#FLAGGA 0\n#KONTO 1930 "Företagskonto {CY - 1}"\n']

  async def test_leaves_what_is_neither_to_the_parser(self, wire: Wire) -> None:
    wire.answer((self.EXPORTED, file(b"abcde")), self.years(1))
    result = await fetch_provider_sie_files("bjornlunden", "token", "user-key-guid")
    assert result["files"][0]["rawContent"] == "abcde"


def wint_list(*items: dict[str, Any]) -> Answer:
  return answers({"Items": items, "Page": 1, "NumPerPage": 200, "TotalItems": len(items)})


def wint_sale(day: str, amount: int) -> dict[str, Any]:
  return {
    "SeriesShortName": "A",
    "Number": 1,
    "BookingDate": f"{day}T00:00:00",
    "Text": "Försäljning",
    "Deleted": False,
    "Transactions": [{"AccountNumber": 1930, "Amount": amount}, {"AccountNumber": 3010, "Amount": -amount}],
  }


def wint_company(*ago: int) -> tuple[str, Answer]:
  years = [{"Id": 9 - n, "Start": f"{CY - n}-01-01T00:00:00", "End": f"{CY - n}-12-31T00:00:00"} for n in ago]
  return "/api/Auth", answers({"Id": 123, "Name": "Bolaget AB", "Org": "556699-0011", "FinancialYears": years})


# Ib is the CURRENT year's: 1930 opened it at 1000, last year's movement from 0.
WINT_ACCOUNTS = (
  "/api/Account",
  wint_list(
    {"Id": "a1", "Name": "Företagskonto", "Number": 1930, "SRU": 7281, "Ib": 1000}, {"Id": "a2", "Name": "Försäljning", "Number": 3010, "SRU": 7410, "Ib": 0}
  ),
)
WINT_THIS_YEAR = (f"BookingDateStart={CY}-01-01", wint_list(wint_sale(f"{CY}-02-01", 500)))
WINT_LAST_YEAR = (f"BookingDateStart={CY - 1}-01-01", wint_list(wint_sale(f"{CY - 1}-05-01", 1000)))


@pytest.mark.asyncio
class TestWint:
  async def test_renders_a_file_per_year_with_its_opening_balances(self, wire: Wire) -> None:
    wire.answer(wint_company(3, 1, 0), WINT_ACCOUNTS, WINT_LAST_YEAR, WINT_THIS_YEAR)
    result = await fetch_provider_sie_files("wint", "jwt-token", None)
    assert result["failedYears"] == []
    assert fiscal_years(result) == [CY - 1, CY]
    assert result["omittedYears"] == [year(CY - 3, default=False)]
    assert not wire.urls(f"BookingDateStart={CY - 3}")
    before, current = (fetched["rawContent"].splitlines() for fetched in result["files"])
    # A zero opening balance is printed: the account has a closing one.
    assert {"#IB 0 1930 0.00", "#UB 0 1930 1000.00", f"#RAR 0 {CY - 1}0101 {CY - 1}1231"} <= set(before)
    assert any(line.startswith('#VER "A" 1 ') for line in before)
    assert {"#IB 0 1930 1000.00", "#UB 0 1930 1500.00", '#FNAMN "Bolaget AB"', "#ORGNR 556699-0011", f"#RAR -1 {CY - 1}0101 {CY - 1}1231"} <= set(current)

  async def test_renders_only_the_newest_year_when_asked(self, wire: Wire) -> None:
    wire.answer(wint_company(3, 1, 0), WINT_ACCOUNTS, WINT_LAST_YEAR, WINT_THIS_YEAR)
    result = await fetch_provider_sie_files("wint", "jwt-token", None, latest_only=True)
    assert [source["year"] for source in result["sourceYears"]] == [CY - 3, CY - 1, CY]
    assert fiscal_years(result) == [CY]

  async def test_reads_the_years_up_to_the_active_one_for_an_older_selection(self, wire: Wire) -> None:
    older = (f"BookingDateStart={CY - 2}-01-01", wint_list(wint_sale(f"{CY - 2}-05-01", 10)))
    wire.answer(wint_company(2, 1, 0), WINT_ACCOUNTS, older, WINT_LAST_YEAR, WINT_THIS_YEAR)
    result = await fetch_provider_sie_files("wint", "jwt-token", None, years=[CY - 2])
    assert fiscal_years(result) == [CY - 2]
    # 1000 at the start of this year, less last year's 1000 and the year's own 10.
    assert "#IB 0 1930 -10.00" in result["files"][0]["rawContent"]

  async def test_fails_a_year_whose_vouchers_cannot_be_read_and_renders_the_active_one(self, wire: Wire) -> None:
    wire.answer(wint_company(1, 0), WINT_ACCOUNTS, (WINT_LAST_YEAR[0], refuses(404, "gone")), WINT_THIS_YEAR)
    result = await fetch_provider_sie_files("wint", "jwt-token", None)
    assert fiscal_years(result) == [CY]
    assert "#IB 0 1930 1000.00" in result["files"][0]["rawContent"]
    [failed] = result["failedYears"]
    assert "404" in failed.pop("error")
    assert failed == {"year": CY - 1, "code": "PROVIDER_SIE_FETCH_FAILED"}

  async def test_fails_both_fiscal_years_of_a_start_year_whose_last_one_cannot_be_read(self, wire: Wire) -> None:
    # A short year, then a changed one: both start in last year, and only the last of the two is read.
    short, changed = (CY - 1, "01-01", f"{CY - 1}-06-30"), (CY - 1, "07-01", f"{CY}-12-31")
    years = [{"Id": n, "Start": f"{start}-{first}T00:00:00", "End": f"{end}T00:00:00"} for n, (start, first, end) in enumerate((short, changed))]
    company = ("/api/Auth", answers({"Id": 123, "Name": "Bolaget AB", "Org": "556699-0011", "FinancialYears": years}))
    wire.answer(company, WINT_ACCOUNTS, WINT_LAST_YEAR, (f"BookingDateStart={CY - 1}-07-01", refuses(404, "gone")))
    result = await fetch_provider_sie_files("wint", "jwt-token", None)
    assert result["files"] == []
    assert [failed["year"] for failed in result["failedYears"]] == [CY - 1, CY - 1]
    assert all(failed["error"].startswith(f"WINT voucher fetch failed for fiscal year {CY - 1}: ") for failed in result["failedYears"])
    assert len(wire.urls("/api/Voucher")) == 1

  async def test_fails_a_year_behind_the_missing_one(self, wire: Wire) -> None:
    older = (f"BookingDateStart={CY - 2}-01-01", wint_list(wint_sale(f"{CY - 2}-05-01", 10)))
    wire.answer(wint_company(2, 1, 0), WINT_ACCOUNTS, older, (WINT_LAST_YEAR[0], refuses(404, "gone")), WINT_THIS_YEAR)
    result = await fetch_provider_sie_files("wint", "jwt-token", None)
    assert fiscal_years(result) == [CY]
    assert result["failedYears"][0]["error"] == f"Opening balances for {CY - 2} could not be derived from WINT's ledger data"
