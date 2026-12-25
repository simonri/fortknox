"""Ports of src/app/api/reports/trial-balance/{.,xlsx,account/[accountNumber]/sources}/__tests__/route.test.ts, over real books where
the TS mocked the generator and the page RPC."""

import functools
import itertools
import json
from datetime import date
from decimal import Decimal
from io import BytesIO
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from api.common.db_error import db_error
from api.reports import data_status, general_ledger, trial_balance
from api.tests.fixtures.accounted_opening_sql import create_accounted_sql
from api.tests.reports.conftest import Books
from openpyxl import load_workbook
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

BALANCE = "/reports/trial-balance"
XLSX = f"{BALANCE}/xlsx"
JUNE = {"from_date": "2026-06-01", "to_date": "2026-06-30"}


def sources(account: str) -> str:
  return f"{BALANCE}/account/{account}/sources"


@pytest.fixture
def balances(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  read = AsyncMock(wraps=trial_balance.generate_trial_balance)
  monkeypatch.setattr(trial_balance, "generate_trial_balance", read)
  return read


@pytest.fixture
def statuses(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  read = AsyncMock(wraps=data_status.build_report_data_status)
  monkeypatch.setattr(data_status, "build_report_data_status", read)
  return read


@pytest_asyncio.fixture
async def ledger(books: Books) -> Books:
  """1931 opens at 1 000, moves 200 in May and 181.51 in June, and 50 out in July."""
  await books.accounts(k1931="Betalkonto")
  await books.verifikat("2026-01-01", ("1931", 1000, 0), ("2081", 0, 1000), source_type="opening_balance")
  await books.verifikat("2026-05-10", ("1931", 200, 0), ("3001", 0, 200))
  await books.verifikat("2026-06-15", ("1931", 181.51, 0), ("3001", 0, 181.51))
  await books.verifikat("2026-07-01", ("1931", 0, 50), ("6110", 50, 0))
  return books


def row_of(report: dict[str, Any], account: str) -> list[Any]:
  row = next(row for row in report["rows"] if row["account_number"] == account)
  return [row[f"{column}_{side}"] for column in ("opening", "period", "closing") for side in ("debit", "credit")]


class TestTrialBalance:
  async def test_returns_401_when_not_authenticated(self, anonymous: httpx.AsyncClient, balances: AsyncMock, statuses: AsyncMock) -> None:
    assert (await anonymous.get(BALANCE, params={"period_id": str(uuid4())})).status_code == 401
    balances.assert_not_awaited()
    statuses.assert_not_awaited()

  async def test_returns_400_when_period_id_is_missing(self, client: httpx.AsyncClient, books: Books, balances: AsyncMock, statuses: AsyncMock) -> None:
    res = await client.get(BALANCE)
    assert (res.status_code, res.json()) == (400, {"error": "period_id is required"})
    balances.assert_not_awaited()
    statuses.assert_not_awaited()

  async def test_returns_the_whole_rakenskapsar_when_no_range_is_given(self, client: httpx.AsyncClient, ledger: Books) -> None:
    res = await client.get(BALANCE, params={"period_id": str(ledger.period_id)})
    assert res.status_code == 200
    report = res.json()["data"]
    assert row_of(report, "1931") == [1000, 0, 381.51, 50, 1331.51, 0]
    assert (report["totalDebit"], report["totalCredit"], report["isBalanced"]) == (1381.51, 1381.51, True)
    assert "yearOpening" not in report

  async def test_a_date_range_inside_the_rakenskapsar_opens_on_the_balance_the_day_before(
    self, client: httpx.AsyncClient, ledger: Books, balances: AsyncMock, statuses: AsyncMock
  ) -> None:
    res = await client.get(BALANCE, params={"period_id": str(ledger.period_id), **JUNE})
    assert row_of(res.json()["data"], "1931") == [1200, 0, 181.51, 0, 1381.51, 0]
    [made] = balances.await_args_list
    assert made.kwargs == {"closing_entry": "include", **JUNE}
    # The status covers the period start to to_date: IB and UB carry the rows before from_date.
    assert res.json()["data_status"]["range"] == {"from": "2026-01-01", "to": "2026-06-30"}
    [status] = statuses.await_args_list
    assert status.kwargs == {"period_id": str(ledger.period_id), "to_date": "2026-06-30"}

  async def test_returns_the_data_status_over_the_whole_rakenskapsar_when_no_range_is_given(self, client: httpx.AsyncClient, books: Books) -> None:
    res = await client.get(BALANCE, params={"period_id": str(books.period_id)})
    assert res.json()["data_status"]["range"] == {"from": "2026-01-01", "to": "2026-12-31"}

  async def test_still_answers_with_the_report_when_the_data_status_could_not_be_read(
    self, client: httpx.AsyncClient, ledger: Books, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    unread = {"unavailable": True, "reason": "bank connection read failed"}
    monkeypatch.setattr(data_status, "build_report_data_status", AsyncMock(return_value=unread))
    res = await client.get(BALANCE, params={"period_id": str(ledger.period_id)})
    assert (res.status_code, res.json()["data_status"]) == (200, unread)
    assert len(res.json()["data"]["rows"]) == 4

  @pytest.mark.parametrize("chosen", [{"from_date": "2025-12-01", "to_date": "2026-06-30"}, {"from_date": "2026-07-01", "to_date": "2026-06-30"}])
  async def test_returns_400_for_a_range_outside_the_rakenskapsar_or_backwards(
    self, client: httpx.AsyncClient, books: Books, balances: AsyncMock, statuses: AsyncMock, chosen: dict[str, str]
  ) -> None:
    assert (await client.get(BALANCE, params={"period_id": str(books.period_id), **chosen})).status_code == 400
    balances.assert_not_awaited()
    statuses.assert_not_awaited()

  async def test_returns_500_with_a_message_when_the_generator_fails(self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(trial_balance, "generate_trial_balance", AsyncMock(side_effect=RuntimeError("boom")))
    res = await client.get(BALANCE, params={"period_id": str(books.period_id)})
    assert res.status_code == 500
    assert isinstance(res.json()["error"], str)


class TestXlsx:
  async def test_returns_401_when_not_authenticated(self, anonymous: httpx.AsyncClient) -> None:
    assert (await anonymous.get(XLSX, params={"period_id": str(uuid4())})).status_code == 401

  async def test_returns_400_when_period_id_is_missing(self, client: httpx.AsyncClient, books: Books, balances: AsyncMock) -> None:
    assert (await client.get(XLSX)).status_code == 400
    balances.assert_not_awaited()

  async def test_returns_400_when_the_period_cannot_be_read(self, client: httpx.AsyncClient, books: Books, balances: AsyncMock) -> None:
    for period_id in (str(uuid4()), "missing"):
      res = await client.get(XLSX, params={"period_id": period_id})
      assert (res.status_code, res.json()) == (400, {"error": "Räkenskapsperioden kunde inte läsas."})
    balances.assert_not_awaited()

  async def test_returns_400_when_the_range_reaches_outside_the_rakenskapsar(self, client: httpx.AsyncClient, books: Books, balances: AsyncMock) -> None:
    assert (await client.get(XLSX, params={"period_id": str(books.period_id), "to_date": "2027-01-31"})).status_code == 400
    balances.assert_not_awaited()

  async def test_exports_the_range_on_screen_and_names_the_file_after_its_last_day(
    self, client: httpx.AsyncClient, ledger: Books, ledger_leases: list[str]
  ) -> None:
    res = await client.get(XLSX, params={"period_id": str(ledger.period_id), **JUNE})
    assert res.status_code == 200
    assert "20260630" in res.headers["Content-Disposition"]
    header, *rows = load_workbook(BytesIO(res.content)).worksheets[0].iter_rows(values_only=True)
    assert header == ("Konto", "Kontonamn", "Klass", "IB Debet", "IB Kredit", "Period Debet", "Period Kredit", "UB Debet", "UB Kredit")
    assert rows[0] == ("1931", "Betalkonto", 1, 1200, 0, 181.51, 0, 1381.51, 0)
    assert len(ledger_leases) == 1

  async def test_names_the_file_after_the_period_end_when_no_range_is_given(self, client: httpx.AsyncClient, books: Books) -> None:
    res = await client.get(XLSX, params={"period_id": str(books.period_id)})
    assert res.status_code == 200
    assert "20261231" in res.headers["Content-Disposition"]


class TestAccountSources:
  async def test_returns_401_when_not_authenticated(self, anonymous: httpx.AsyncClient) -> None:
    assert (await anonymous.get(sources("1930"), params={"fiscal_period_id": str(uuid4())})).status_code == 401

  async def test_returns_400_when_fiscal_period_id_is_missing(self, client: httpx.AsyncClient, books: Books) -> None:
    assert (await client.get(sources("1931"))).status_code == 400

  async def test_returns_404_when_the_account_is_unknown_for_the_company(self, client: httpx.AsyncClient, books: Books) -> None:
    res = await client.get(sources("9998"), params={"fiscal_period_id": str(books.period_id)})
    assert (res.status_code, res.json()) == (404, {"error": "Konto saknas"})

  @pytest.mark.parametrize("cursor", ["notadate|5", "2026-05-02|5|x' or 1=1", "2026-05-02", "2026-05-02|x"])
  async def test_returns_400_for_a_cursor_it_did_not_hand_out(self, client: httpx.AsyncClient, ledger: Books, cursor: str) -> None:
    res = await client.get(sources("1931"), params={"fiscal_period_id": str(ledger.period_id), "cursor": cursor})
    assert (res.status_code, res.json()) == (400, {"error": "Invalid cursor"})

  async def test_returns_mapped_lines_for_an_account(self, client: httpx.AsyncClient, books: Books) -> None:
    await books.accounts(k1931="Betalkonto")
    second = await books.verifikat("2026-05-03", ("1931", 0, 700), ("6110", 700, 0), dimensions={"1": "KS01"}, description="Hyra", voucher_series="B")
    first = await books.verifikat("2026-05-02", ("1931", 1250, 0), ("3001", 0, 1250), description="Provision")
    await books.verifikat("2026-05-02", ("1931", 9, 0), ("3001", 0, 9), status="draft")
    res = await client.get(sources("1931"), params={"fiscal_period_id": str(books.period_id)})
    assert res.status_code == 200
    common = {"voucher_series": "A", "debit": 0, "credit": 0}
    assert res.json()["data"] == {
      "account_number": "1931",
      "account_name": "Betalkonto",
      "lines": [
        {**common, "journal_entry_id": first, "voucher_number": 2, "date": "2026-05-02", "description": "Provision", "debit": 1250},
        {
          **common,
          "journal_entry_id": second,
          "voucher_number": 1,
          "voucher_series": "B",
          "date": "2026-05-03",
          "description": "Hyra",
          "credit": 700,
          "dimensions": {"1": "KS01"},
        },
      ],
      "next_cursor": None,
    }

  async def test_only_the_lines_of_the_filtered_object(self, client: httpx.AsyncClient, books: Books) -> None:
    await books.accounts(k1931="Betalkonto")
    tagged = await books.verifikat("2026-05-03", ("1931", 700, 0), ("3001", 0, 700), dimensions={"6": "P001", "1": "KS01"})
    await books.verifikat("2026-05-04", ("1931", 5, 0), ("3001", 0, 5), dimensions={"6": "P002"})
    params = {"fiscal_period_id": str(books.period_id), "dim_no": "6"}
    res = await client.get(sources("1931"), params={**params, "dim_code": "P001"})
    assert [line["journal_entry_id"] for line in res.json()["data"]["lines"]] == [tagged]
    assert (await client.get(sources("1931"), params=params)).status_code == 400

  async def test_a_page_of_500_with_a_cursor_at_its_last_line_when_more_follow(self, client: httpx.AsyncClient, books: Books) -> None:
    await books.accounts(k3001="Försäljning")
    entry = await books.verifikat("2026-05-02")
    await books.session.execute(
      text("""
        INSERT INTO journal_entry_lines (id, journal_entry_id, account_number, debit_amount, credit_amount, currency)
        SELECT CAST('00000000-0000-4000-8000-' || lpad(i::text, 12, '0') AS uuid), CAST(:e AS uuid), '3001', i, 0, 'SEK' FROM generate_series(1, 501) i
      """),
      {"e": entry},
    )
    params = {"fiscal_period_id": str(books.period_id)}
    data = (await client.get(sources("3001"), params=params)).json()["data"]
    assert [line["debit"] for line in data["lines"]] == list(range(1, 501))
    assert data["next_cursor"] == "2026-05-02|1|00000000-0000-4000-8000-000000000500"
    rest = (await client.get(sources("3001"), params={**params, "cursor": data["next_cursor"]})).json()["data"]
    assert ([line["debit"] for line in rest["lines"]], rest["next_cursor"]) == ([501], None)
    # An older two-part cursor resumes after its whole voucher number.
    older = (await client.get(sources("3001"), params={**params, "cursor": "2026-05-02|1"})).json()["data"]
    assert older["lines"] == []
    await books.session.execute(text("DELETE FROM journal_entry_lines WHERE journal_entry_id = CAST(:e AS uuid) AND debit_amount = 501"), {"e": entry})
    exactly = (await client.get(sources("3001"), params=params)).json()["data"]
    assert (len(exactly["lines"]), exactly["next_cursor"]) == (500, None)

  async def test_returns_500_when_the_page_cannot_be_read(self, client: httpx.AsyncClient, ledger: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    timeout = db_error({"code": "57014", "message": "canceling statement due to statement timeout"}, "get_general_ledger_account_page failed")
    monkeypatch.setattr(general_ledger, "get_general_ledger_account_page", AsyncMock(side_effect=timeout))
    assert (await client.get(sources("1931"), params={"fiscal_period_id": str(ledger.period_id)})).status_code >= 500

  async def test_limits_the_lines_to_the_report_range(self, client: httpx.AsyncClient, ledger: Books) -> None:
    params = {"fiscal_period_id": str(ledger.period_id)}
    inside = (await client.get(sources("1931"), params={**params, **JUNE})).json()["data"]
    assert [line["date"] for line in inside["lines"]] == ["2026-06-15"]
    whole = (await client.get(sources("1931"), params=params)).json()["data"]
    assert [line["date"] for line in whole["lines"]] == ["2026-01-01", "2026-05-10", "2026-06-15", "2026-07-01"]

  async def test_returns_400_when_the_range_reaches_outside_the_rakenskapsar(self, client: httpx.AsyncClient, ledger: Books) -> None:
    params = {"fiscal_period_id": str(ledger.period_id), "from_date": "2025-12-01"}
    assert (await client.get(sources("1931"), params=params)).status_code == 400

  async def test_returns_404_when_the_rakenskapsar_is_not_the_companys(self, client: httpx.AsyncClient, ledger: Books) -> None:
    res = await client.get(sources("1931"), params={"fiscal_period_id": str(uuid4()), "to_date": "2026-06-30"})
    assert (res.status_code, res.json()) == (404, {"error": "Räkenskapsåret saknas"})


async def test_reads_an_accounts_page_as_the_sql_function_does(ledger: Books) -> None:
  """get_general_ledger_account_page of Accounted's schema, for a company whose summaries are not built."""
  tagged = await ledger.verifikat("2026-06-15", ("1931", 7, 0), ("1931", 3, 0), ("3001", 0, 10), dimensions={"6": "P001", "1": "K"})
  # The opening-balance twins bring their own copy.
  await create_accounted_sql(ledger.session, ("ledger_account_days_ready",))
  await create_accounted_sql(ledger.session, ("get_general_ledger_account_page",))

  async def sql_page(limit: int, after: Any, scope: dict[str, Any]) -> dict[str, Any]:
    day, voucher, line = after or (None, None, None)
    row = await ledger.session.execute(
      text("""
        SELECT pg_temp.get_general_ledger_account_page(:c, :p, '1931', CAST(:from_date AS date), CAST(:to_date AS date),
          CAST(:exclude_entry_id AS uuid), CAST(:dimensions AS jsonb), CAST(:day AS date), :voucher, CAST(:line AS uuid), :limit)::text
      """),
      {
        "c": ledger.company_id,
        "p": ledger.period_id,
        "limit": limit,
        "voucher": voucher,
        "line": line and str(line),
        **{
          key: date.fromisoformat(value) if value else None for key, value in (("day", day), ("from_date", scope["from_date"]), ("to_date", scope["to_date"]))
        },
        "exclude_entry_id": scope["exclude_entry_id"],
        "dimensions": json.dumps(scope["dimensions"]) if scope["dimensions"] else None,
      },
    )
    return json.loads(row.scalar_one(), parse_float=Decimal)

  page = functools.partial(general_ledger.get_general_ledger_account_page, ledger.session, ledger.company_id, ledger.period_id, "1931")
  every = (await page(limit=5000))["lines"]
  assert len(every) == 6
  positions = [None, *((line["entry_date"], line["voucher_number"], line["line_id"]) for line in every)]
  ranges = [(None, None), ("2026-06-01", "2026-06-30"), ("2026-05-11", None)]
  filters = [None, {"6": "P001"}, {"6": "P001", "1": "K"}, {"6": "P009"}]
  for after, (from_date, to_date), dimensions in itertools.product(positions, ranges, filters):
    for exclude_entry_id, limit in ((None, 2), (tagged, 501)):
      scope: dict[str, Any] = {"from_date": from_date, "to_date": to_date, "exclude_entry_id": exclude_entry_id, "dimensions": dimensions}
      assert await page(limit=limit, after=after, **scope) == await sql_page(limit, after, scope), (after, scope)
