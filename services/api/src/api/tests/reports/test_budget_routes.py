"""Port of src/app/api/budgets/__tests__/budgets.test.ts, over real budgets where the TS mocked the service, with what the service
does (src/lib/budgets/service.ts) asserted through the same doors. Only the file import is a stand-in."""

from datetime import date
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.sie import budget_import
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.reports.conftest import Books
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

DOORS = [
  ("GET", "/budgets"),
  ("POST", "/budgets"),
  ("PATCH", "/budgets/{id}"),
  ("DELETE", "/budgets/{id}"),
  ("GET", "/budgets/{id}/grid"),
  ("POST", "/budgets/{id}/lines"),
  ("POST", "/budgets/{id}/spread"),
  ("POST", "/budgets/{id}/copy-actuals"),
  ("POST", "/budgets/{id}/import"),
  ("POST", "/budgets/{id}/import/preview"),
]
FILE = {"file": ("fortnox.se", b"#PBUDGET 0 202601 3010 {} -1000\n")}


@pytest_asyncio.fixture
async def budget(books: Books) -> str:
  await books.accounts(k3010="Försäljning", k5010="Lokalhyra")
  return await books.insert("budgets", fiscal_period_id=books.period_id, name="Budget 2026", is_default=True)


@pytest.fixture
def imports(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  door = AsyncMock(return_value=OperationOutcome(ok=True, data={"cells": 1}))
  monkeypatch.setattr(budget_import, "import_budget_file", door)
  return door


async def saved_lines(books: Books, budget: str) -> dict[tuple[str, str, str], float]:
  rows = await books.session.execute(
    text("SELECT account_number, to_char(month, 'YYYY-MM') AS month, dimensions::text AS tag, amount FROM budget_lines WHERE budget_id = :b"), {"b": budget}
  )
  return {(row.account_number, row.month, row.tag): float(row.amount) for row in rows}


def code_of(res: httpx.Response) -> tuple[int, str]:
  return res.status_code, res.json()["error"]["code"]


async def last_year(books: Books) -> str:
  period = str(
    await insert_fiscal_period(books.session, books.user_id, books.company_id, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025")
  )
  await books.verifikat("2025-06-10", ("1930", 300, 0), ("3010", 0, 300), fiscal_period_id=period)
  await books.verifikat("2025-07-10", ("1930", 700, 0), ("3010", 0, 700), dimensions={"6": "H1"}, fiscal_period_id=period)
  await books.verifikat("2025-07-11", ("5010", 40, 0), ("1930", 0, 40), fiscal_period_id=period)
  return period


@pytest.mark.parametrize(("method", "path"), DOORS)
async def test_401_before_anything_is_read_or_written(anonymous: httpx.AsyncClient, method: str, path: str) -> None:
  assert (await anonymous.request(method, path.format(id=uuid4()))).status_code == 401


@pytest.mark.parametrize(("method", "path"), [door for door in DOORS if door[0] != "GET" and not door[1].endswith("preview")])
async def test_a_viewer_writes_nothing(client: httpx.AsyncClient, books: Books, budget: str, method: str, path: str) -> None:
  await books.role("viewer")
  assert (await client.request(method, path.format(id=budget), json={})).status_code == 403


class TestListAndCreate:
  async def test_lists_the_years_budgets(self, client: httpx.AsyncClient, books: Books, budget: str) -> None:
    await books.insert("budgets", fiscal_period_id=books.period_id, name="Gammal", archived_at="2026-02-01T00:00:00+00:00")
    listed = (await client.get("/budgets", params={"fiscal_period_id": str(books.period_id)})).json()["data"]["budgets"]
    assert [(b["budget_id"], b["name"], b["is_default"], b["archived"], b["archived_at"]) for b in listed] == [(budget, "Budget 2026", True, False, None)]
    with_archived = (await client.get("/budgets", params={"include_archived": "true"})).json()["data"]["budgets"]
    assert {b["name"]: b["archived"] for b in with_archived} == {"Budget 2026": False, "Gammal": True}
    assert (await client.get("/budgets", params={"fiscal_period_id": str(uuid4())})).json()["data"] == {"budgets": []}

  async def test_400_for_a_year_that_is_no_id_and_a_create_without_a_name(self, client: httpx.AsyncClient, books: Books) -> None:
    assert (await client.get("/budgets", params={"fiscal_period_id": "2027"})).status_code == 400
    assert (await client.post("/budgets", json={"fiscal_period_id": str(books.period_id)})).status_code == 400

  async def test_201_creates_and_a_taken_name_is_409(self, client: httpx.AsyncClient, books: Books) -> None:
    body = {"fiscal_period_id": str(books.period_id), "name": " Årets budget "}
    created = await client.post("/budgets", json=body)
    assert created.status_code == 201
    made = created.json()["data"]["budget"]
    # The year's first budget is its default; the next is not.
    assert (made["name"], made["is_default"], made["fiscal_period_id"]) == ("Årets budget", True, str(books.period_id))
    second = await client.post("/budgets", json={**body, "name": "Prognos 2"})
    assert second.json()["data"]["budget"]["is_default"] is False
    assert code_of(await client.post("/budgets", json={**body, "name": "ÅRETS BUDGET"})) == (409, "BUDGET_NAME_TAKEN")
    assert code_of(await client.post("/budgets", json={**body, "fiscal_period_id": str(uuid4())})) == (404, "PERIOD_NOT_FOUND")


class TestUpdateAndDelete:
  async def test_sets_the_default_with_the_id_from_the_path(self, client: httpx.AsyncClient, books: Books, budget: str) -> None:
    other = await books.insert("budgets", fiscal_period_id=books.period_id, name="Prognos 2")
    res = await client.patch(f"/budgets/{other}", json={"is_default": True, "budget_id": "ignored"})
    assert res.status_code == 200, res.text
    assert res.json()["data"]["budget"]["budget_id"] == other
    listed = (await client.get("/budgets")).json()["data"]["budgets"]
    assert {b["budget_id"]: b["is_default"] for b in listed} == {budget: False, other: True}
    assert code_of(await client.patch(f"/budgets/{other}", json={"name": "budget 2026"})) == (409, "BUDGET_NAME_TAKEN")

  async def test_archiving_takes_the_default_away_and_makes_it_read_only(self, client: httpx.AsyncClient, budget: str) -> None:
    archived = (await client.patch(f"/budgets/{budget}", json={"archived": True})).json()["data"]["budget"]
    assert (archived["archived"], archived["is_default"], archived["archived_at"] is not None) == (True, False, True)
    assert code_of(await client.patch(f"/budgets/{budget}", json={"is_default": True})) == (409, "BUDGET_ARCHIVED")
    assert code_of(await client.patch(f"/budgets/{budget}", json={"is_default": True, "archived": True})) == (400, "VALIDATION_ERROR")
    for door, body in (
      ("lines", {"lines": [{"account_number": "3010", "month": "2026-01", "amount": 1}]}),
      ("spread", {"account_number": "3010", "amount": 1}),
      ("copy-actuals", {}),
    ):
      assert code_of(await client.post(f"/budgets/{budget}/{door}", json=body)) == (409, "BUDGET_ARCHIVED")
    restored = (await client.patch(f"/budgets/{budget}", json={"archived": False})).json()["data"]["budget"]
    assert (restored["archived"], restored["is_default"]) == (False, False)

  async def test_400_for_an_empty_patch_and_404_for_an_unknown_or_malformed_id(self, client: httpx.AsyncClient, books: Books, budget: str) -> None:
    assert (await client.patch(f"/budgets/{budget}", json={})).status_code == 400
    assert code_of(await client.delete("/budgets/x")) == (404, "BUDGET_NOT_FOUND")
    assert code_of(await client.delete(f"/budgets/{uuid4()}")) == (404, "BUDGET_NOT_FOUND")

  async def test_deletes(self, client: httpx.AsyncClient, books: Books, budget: str) -> None:
    await books.insert("budget_lines", budget_id=budget, account_number="3010", month="2026-01-01", amount=-10)
    res = await client.delete(f"/budgets/{budget}")
    assert (res.status_code, res.json()) == (200, {"data": {"deleted": True, "budget_id": budget}})
    assert (await client.get("/budgets")).json()["data"]["budgets"] == []
    assert await saved_lines(books, budget) == {}


class TestGrid:
  async def test_the_views_of_a_budget(self, client: httpx.AsyncClient, books: Books, budget: str) -> None:
    async def grid(**params: str) -> dict[str, Any]:
      return (await client.get(f"/budgets/{budget}/grid", params=params)).json()["data"]

    await books.insert("budget_lines", budget_id=budget, account_number="3010", month="2026-01-01", amount=-10)
    assert ((view := await grid())["mode"], view["editable"], view["has_tagged_lines"], view["dimensions"]) == ("untagged", True, False, {})
    await books.insert("budget_lines", budget_id=budget, account_number="3010", month="2026-01-01", amount=-5, dimensions={"6": "H1"})
    await books.insert("budget_lines", budget_id=budget, account_number="5010", month="2026-12-01", amount=7.5, dimensions={"6": "H1", "1": "A"})

    # A budget with tagged lines opens on their sum, which has no single line to write to.
    view = await grid()
    assert (view["mode"], view["editable"], view["has_tagged_lines"], view["dimensions"]) == ("sum", False, True, None)
    assert view["months"] == [f"2026-{month:02d}" for month in range(1, 13)]
    assert view["fiscal_period"]["period_end"] == "2026-12-31"
    assert view["rows"] == [
      {"account_number": "3010", "account_name": "Försäljning", "amounts": [-15] + [0] * 11},
      {"account_number": "5010", "account_name": "Lokalhyra", "amounts": [0] * 11 + [7.5]},
    ]
    # One exact tag: not the line that carries another beside it.
    tagged = await grid(dim_no="6", dim_code="H1")
    assert (tagged["mode"], tagged["editable"], tagged["dimensions"]) == ("tag", True, {"6": "H1"})
    assert [(row["account_number"], row["amounts"][0]) for row in tagged["rows"]] == [("3010", -5)]
    assert [(row["account_number"], row["amounts"][0]) for row in (await grid(mode="untagged"))["rows"]] == [("3010", -10)]

  async def test_400_for_half_a_tag_and_404_for_an_unknown_budget(self, client: httpx.AsyncClient, books: Books, budget: str) -> None:
    assert (await client.get(f"/budgets/{budget}/grid", params={"dim_no": "6"})).status_code == 400
    assert (await client.get(f"/budgets/{budget}/grid", params={"mode": "tag"})).status_code == 400
    assert code_of(await client.get(f"/budgets/{uuid4()}/grid")) == (404, "BUDGET_NOT_FOUND")


class TestAmounts:
  async def test_saves_the_grids_changed_cells(self, client: httpx.AsyncClient, books: Books, budget: str) -> None:
    async def save(*lines: dict[str, Any]) -> httpx.Response:
      return await client.post(f"/budgets/{budget}/lines", json={"lines": lines})

    january = {"account_number": "3010", "month": "2026-01", "amount": -1000}
    res = await save(january, {**january, "month": "2026-02", "amount": 1.005, "dimensions": {"6": "H1"}})
    assert res.json() == {"data": {"budget_id": budget, "inserted": 2, "updated": 0, "deleted": 0, "unchanged": 0}}
    assert await saved_lines(books, budget) == {("3010", "2026-01", "{}"): -1000, ("3010", "2026-02", '{"6": "H1"}'): 1.01}
    assert (await save({**january, "amount": 0})).json()["data"]["deleted"] == 1
    assert list(await saved_lines(books, budget)) == [("3010", "2026-02", '{"6": "H1"}')]
    refused = await save({**january, "month": "2027-01"})
    assert code_of(refused) == (400, "BUDGET_MONTH_OUTSIDE_YEAR")
    assert refused.json()["error"]["details"] == {"months": ["2027-01-01"], "period_start": "2026-01-01", "period_end": "2026-12-31"}

  @pytest.mark.parametrize("wrong", [{"account_number": "1930"}, {"account_number": 3010}, {"month": "2026-13"}, {"amount": 1e13}])
  async def test_400_for_a_line_that_is_no_budget_line(self, client: httpx.AsyncClient, books: Books, budget: str, wrong: dict[str, Any]) -> None:
    line = {"account_number": "3010", "month": "2026-01", "amount": 1, **wrong}
    assert (await client.post(f"/budgets/{budget}/lines", json={"lines": [line]})).status_code == 400
    assert await saved_lines(books, budget) == {}

  async def test_spreads_evenly_or_by_last_years_months(self, client: httpx.AsyncClient, books: Books, budget: str) -> None:
    period = await last_year(books)
    body = {"account_number": "3010", "amount": -12000}
    preview = (await client.post(f"/budgets/{budget}/spread", params={"dry_run": "true"}, json=body)).json()["data"]
    assert (preview["method"], preview["fell_back_to_even"], preview["inserted"]) == ("even", False, 12)
    assert [m["amount"] for m in preview["months"]] == [-1000] * 12
    assert await saved_lines(books, budget) == {}

    season = (await client.post(f"/budgets/{budget}/spread", json={**body, "method": "last_year"})).json()["data"]
    assert season["inserted"] == 2
    assert await saved_lines(books, budget) == {("3010", "2026-06", "{}"): -3600, ("3010", "2026-07", "{}"): -8400}
    tagged = {**body, "method": "last_year", "dimensions": {"6": "H1"}, "source_fiscal_period_id": period}
    assert (await client.post(f"/budgets/{budget}/spread", json=tagged)).json()["data"]["inserted"] == 1
    assert (await saved_lines(books, budget))["3010", "2026-07", '{"6": "H1"}'] == -12000

  async def test_copies_last_years_result(self, client: httpx.AsyncClient, books: Books, budget: str) -> None:
    copy = f"/budgets/{budget}/copy-actuals"
    assert code_of(await client.post(copy, json={"percent_change": 5})) == (404, "BUDGET_SOURCE_YEAR_NOT_FOUND")
    period = await last_year(books)
    preview = (await client.post(copy, params={"dry_run": "true"}, json={"percent_change": 5})).json()["data"]
    assert (preview["inserted"], preview["source_fiscal_period_id"], preview["accounts"]) == (3, period, ["3010", "5010"])
    assert await saved_lines(books, budget) == {}
    await client.post(copy, json={"percent_change": 5})
    assert await saved_lines(books, budget) == {("3010", "2026-06", "{}"): -315, ("3010", "2026-07", "{}"): -735, ("5010", "2026-07", "{}"): 42}
    only = (await client.post(copy, json={"account_numbers": ["5010"]})).json()["data"]
    assert (only["accounts"], only["updated"]) == (["5010"], 1)


class TestImport:
  async def test_400_without_a_file_or_with_an_unknown_sign(self, client: httpx.AsyncClient, books: Books, budget: str, imports: AsyncMock) -> None:
    url = f"/budgets/{budget}/import"
    # A form field beside no file: httpx sends multipart only when there is a file part.
    without = await client.post(url, files={"replace": (None, "true")})
    assert (without.status_code, without.json()) == (400, {"error": "file is required", "type": "validation_error"})
    upside_down = await client.post(url, files=FILE, data={"sign": "upside_down"})
    assert (upside_down.status_code, upside_down.json()["error"]) == (400, "sign must be debit_positive or revenue_positive")
    assert code_of(await client.post(url, json={})) == (400, "BUDGET_IMPORT_UNREADABLE")
    imports.assert_not_awaited()

  async def test_404_for_a_malformed_id_and_the_services_unknown_budget(self, client: httpx.AsyncClient, books: Books, imports: AsyncMock) -> None:
    assert code_of(await client.post("/budgets/nope/import", files=FILE)) == (404, "BUDGET_NOT_FOUND")
    imports.assert_not_awaited()
    imports.return_value = OperationOutcome(ok=False, code="BUDGET_NOT_FOUND")
    assert code_of(await client.post(f"/budgets/{uuid4()}/import", files=FILE)) == (404, "BUDGET_NOT_FOUND")

  async def test_previews_through_preview_and_imports_through_the_door_itself(
    self, client: httpx.AsyncClient, books: Books, budget: str, imports: AsyncMock
  ) -> None:
    imports.return_value = OperationOutcome(ok=True, dry_run=True, preview={"cells": 1})
    res = await client.post(f"/budgets/{budget}/import/preview", files=FILE, data={"sign": "revenue_positive", "replace": "true"})
    assert (res.status_code, res.json()) == (200, {"data": {"cells": 1}})
    file = {"budget_id": budget, "filename": "fortnox.se", "content": FILE["file"][1]}
    assert imports.await_args is not None
    assert imports.await_args.kwargs == {**file, "sign": "revenue_positive", "replace": True, "dry_run": True}

    imports.return_value = OperationOutcome(ok=True, data={"cells": 1})
    assert (await client.post(f"/budgets/{budget}/import", files=FILE)).json() == {"data": {"cells": 1}}
    assert imports.await_args.kwargs == {**file, "sign": None, "replace": None, "dry_run": False}

    # The preview only reads.
    await books.role("viewer")
    assert (await client.post(f"/budgets/{budget}/import/preview", files=FILE)).status_code == 200
