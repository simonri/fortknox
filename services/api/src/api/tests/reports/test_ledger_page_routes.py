"""Ports of src/app/api/reports/general-ledger/lines/__tests__/route.test.ts and journal-register/page/__tests__/route.test.ts, over
a real ledger where the TS mocked the generators."""

from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from api.reports import general_ledger, journal_register
from api.reports.general_ledger_rows import LedgerRowSort
from api.tests.reports.conftest import Books

pytestmark = pytest.mark.asyncio

LINES = "/reports/general-ledger/lines"
REGISTER = "/reports/journal-register/page"
LINE_ID = "00000000-0000-4000-8000-000000000042"
CURSOR = {"after_date": "2026-06-01", "after_voucher": "12", "after_line": LINE_ID}


@pytest.fixture
def pages(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  read = AsyncMock(return_value={"lines": [], "next": None})
  monkeypatch.setattr(general_ledger, "generate_general_ledger_account_page", read)
  return read


@pytest.fixture
def arranged(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  read = AsyncMock(return_value={"lines": [], "line_count": 0, "next_offset": None, "matched": None})
  monkeypatch.setattr(general_ledger, "generate_general_ledger_arranged_page", read)
  return read


@pytest_asyncio.fixture
async def ledger(books: Books) -> Books:
  await books.accounts(k1930="Företagskonto", k5010="Lokalhyra")
  await books.verifikat("2026-05-01", ("5010", 100, 0), ("1930", 0, 100), description="Hyra maj")
  await books.verifikat("2026-06-01", ("5010", 8000, 0), ("1930", 0, 8000), description="Hyra juni", dimensions={"1": "KS01"})
  await books.verifikat("2026-06-03", ("1930", 500, 0), ("5010", 0, 500), description="Återbetalning")
  return books


class TestGeneralLedgerLines:
  @pytest.fixture
  def asked(self, client: httpx.AsyncClient, books: Books) -> Any:
    async def get(**params: str) -> httpx.Response:
      return await client.get(LINES, params={"period_id": str(books.period_id), "account": "1930", **params})

    return get

  async def test_401_when_not_authenticated(self, anonymous: httpx.AsyncClient) -> None:
    assert (await anonymous.get(LINES, params={"account": "1930"})).status_code == 401

  @pytest.mark.parametrize("wrong", [{"period_id": ""}, {"account": ""}, {"account": "1930' or 1=1"}])
  async def test_400_without_a_period_or_a_four_digit_account(self, asked: Any, pages: AsyncMock, wrong: dict[str, str]) -> None:
    assert (await asked(**wrong)).status_code == 400
    pages.assert_not_awaited()

  @pytest.mark.parametrize(
    "cursor",
    [{"after_date": "2026-06-01"}, {**CURSOR, "after_line": "not-a-uuid"}, {**CURSOR, "after_date": "1 June"}, {**CURSOR, "after_voucher": "-1"}],
  )
  async def test_400_for_a_partial_or_malformed_cursor(self, asked: Any, pages: AsyncMock, cursor: dict[str, str]) -> None:
    assert (await asked(**cursor)).status_code == 400
    pages.assert_not_awaited()

  @pytest.mark.parametrize("more", [{}, {"sort": "date_desc"}])
  async def test_404_when_the_period_is_not_the_companys(self, asked: Any, books: Books, pages: AsyncMock, arranged: AsyncMock, more: dict[str, str]) -> None:
    other = await books.insert("fiscal_periods", name="2026", period_start="2026-01-01", period_end="2026-12-31", company_id=uuid4())
    res = await asked(period_id=other, **more)
    assert (res.status_code, res.json()["error"]["code"]) == (404, "PERIOD_NOT_FOUND")
    pages.assert_not_awaited()
    arranged.assert_not_awaited()

  async def test_reads_the_page_after_the_cursor_in_the_window_under_the_filter(self, asked: Any, books: Books, pages: AsyncMock) -> None:
    window = {"from_date": "2026-06-01", "to_date": "2026-06-30"}
    res = await asked(**window, dim_no="1", dim_code="KS01", **CURSOR)
    assert (res.status_code, res.json()) == (200, {"data": {"lines": [], "next": None}})
    [call] = pages.await_args_list
    assert call.args[1:] == (books.company_id, str(books.period_id), "1930")
    assert call.kwargs == {**window, "dimensions": {"1": "KS01"}, "after": ("2026-06-01", 12, LINE_ID)}
    assert (await asked(from_date="2025-06-01")).status_code == 400
    assert (await asked(dim_no="1")).status_code == 400

  async def test_the_first_page_is_the_ledger_and_nothing_more(self, asked: Any, ledger: Books) -> None:
    res = await asked()
    assert res.status_code == 200
    page = res.json()["data"]
    assert set(page) == {"lines", "next"}
    assert [(line["date"], line["debit"], line["credit"], line["balance"]) for line in page["lines"]] == [
      ("2026-05-01", 0, 100, -100),
      ("2026-06-01", 0, 8000, -8100),
      ("2026-06-03", 500, 0, -7600),
    ]

  async def test_reads_an_empty_sort_search_or_offset_as_none(self, asked: Any, pages: AsyncMock, arranged: AsyncMock) -> None:
    assert (await asked(sort="", search="   ", offset="")).status_code == 200
    pages.assert_awaited_once()
    arranged.assert_not_awaited()

  @pytest.mark.parametrize(
    "wrong",
    [
      *({"sort": sort} for sort in ("balance_asc", "date", "date_up", "date_asc,voucher_asc", "date_asc' or 1=1")),
      *({"search": search} for search in ("a" * 201, "\U0001f600" * 101)),
      *({"sort": "date_desc", "offset": offset} for offset in ("-1", "1.5", "ten", "12345678")),
      *({**CURSOR, **arrangement} for arrangement in ({"sort": "date_desc"}, {"search": "hyra"}, {"offset": "500"})),
    ],
  )
  async def test_400_for_an_arrangement_it_does_not_know(self, asked: Any, pages: AsyncMock, arranged: AsyncMock, wrong: dict[str, str]) -> None:
    assert (await asked(**wrong)).status_code == 400
    pages.assert_not_awaited()
    arranged.assert_not_awaited()

  async def test_arranges_the_account_in_the_window_from_the_offset(self, asked: Any, books: Books, pages: AsyncMock, arranged: AsyncMock) -> None:
    window = {"from_date": "2026-06-01", "to_date": "2026-06-30"}
    res = await asked(**window, dim_no="1", dim_code="KS01", sort="credit_desc", search=" 12 500 kr ", offset="500")
    assert res.json() == {"data": arranged.return_value}
    [call] = arranged.await_args_list
    assert call.args[1:] == (books.company_id, str(books.period_id), "1930")
    assert call.kwargs == {**window, "dimensions": {"1": "KS01"}, "sort": LedgerRowSort("credit", False), "search": "12 500 kr", "offset": 500}
    pages.assert_not_awaited()

  @pytest.mark.parametrize(
    ("params", "expected"),
    [
      ({"sort": "date_desc"}, {"sort": LedgerRowSort("date", False), "search": None, "offset": 0}),
      ({"search": "A71"}, {"sort": None, "search": "A71", "offset": 0}),
      ({"offset": "500"}, {"sort": None, "search": None, "offset": 500}),
    ],
  )
  async def test_takes_each_alone(self, asked: Any, arranged: AsyncMock, params: dict[str, str], expected: dict[str, Any]) -> None:
    assert (await asked(**params)).status_code == 200
    kwargs = arranged.await_args_list[0].kwargs
    assert {key: kwargs[key] for key in expected} == expected

  async def test_a_search_keeps_the_balances_of_the_ledger(self, asked: Any, ledger: Books) -> None:
    page = (await asked(search="hyra", sort="date_desc")).json()["data"]
    assert [(line["description"], line["balance"]) for line in page["lines"]] == [("Hyra juni", -8100), ("Hyra maj", -100)]
    assert (page["line_count"], page["next_offset"], page["matched"]) == (2, None, {"debit": 0, "credit": 8100})

  @pytest.mark.parametrize("more", [{}, {"search": "hyra"}])
  async def test_500_when_the_account_cannot_be_read(self, asked: Any, pages: AsyncMock, arranged: AsyncMock, more: dict[str, str]) -> None:
    pages.side_effect = arranged.side_effect = RuntimeError("get_general_ledger_account_page failed")
    res = await asked(**more)
    assert (res.status_code, res.json()["error"]["code"]) == (500, "REPORT_GENERATION_FAILED")


class TestJournalRegisterPage:
  async def test_401_when_not_authenticated(self, anonymous: httpx.AsyncClient) -> None:
    assert (await anonymous.get(REGISTER)).status_code == 401

  async def test_400_without_a_period(self, client: httpx.AsyncClient, books: Books) -> None:
    res = await client.get(REGISTER)
    assert (res.status_code, res.json()) == (400, {"error": "period_id is required"})

  @pytest.mark.parametrize(
    "cursor",
    [
      {"after_series": "A"},
      {"after_series": "A", "after_number": "x", "after_id": LINE_ID},
      {"after_series": "A", "after_number": "12", "after_id": "not-a-uuid"},
      {"after_series": "", "after_number": "12", "after_id": LINE_ID},
      *({"after_series": series, "after_number": "12", "after_id": LINE_ID} for series in ("A" * 101, "\U0001f600" * 51)),
    ],
  )
  async def test_400_for_a_partial_or_malformed_cursor(self, client: httpx.AsyncClient, books: Books, cursor: dict[str, str]) -> None:
    res = await client.get(REGISTER, params={"period_id": str(books.period_id), **cursor})
    assert (res.status_code, res.json()) == (400, {"error": "after_series, after_number and after_id go together"})

  async def test_the_first_page_with_the_totals_and_the_next_one_after_it(
    self, client: httpx.AsyncClient, ledger: Books, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    whole = journal_register.generate_journal_register_page

    async def two_at_a_time(*args: Any, **kwargs: Any) -> dict[str, Any]:
      return await whole(*args, **kwargs, limit=2)

    monkeypatch.setattr(journal_register, "generate_journal_register_page", two_at_a_time)
    first = (await client.get(REGISTER, params={"period_id": str(ledger.period_id)})).json()["data"]
    assert [entry["description"] for entry in first["entries"]] == ["Hyra maj", "Hyra juni"]
    assert (first["totals"]["total_entries"], first["totals"]["total_debit"]) == (3, 8600)
    after = {f"after_{name}": first["next"][key] for name, key in (("series", "voucher_series"), ("number", "voucher_number"), ("id", "id"))}
    second = (await client.get(REGISTER, params={"period_id": str(ledger.period_id), **after})).json()["data"]
    assert ([entry["description"] for entry in second["entries"]], second["next"], "totals" in second) == (["Återbetalning"], None, False)
