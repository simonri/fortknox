"""Ports of src/app/api/reports/vat-declaration/check-reviews/__tests__/route.test.ts and not-momsredovisning/__tests__/route.test.ts.
The services have their own tests (tests/vat): a refusal or a result they answer is stood in here, and the lists read real rows."""

from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from api.tests.reports.conftest import Books
from api.vat import check_review_service, momsredovisning_marks
from api.vat.check_review_service import VatCheckReviewTarget
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

REVIEWS = "/reports/vat-declaration/check-reviews"
MARKS = "/reports/vat-declaration/not-momsredovisning"
ENTRY_ID = "33333333-3333-4333-8333-333333333333"
QUARTER = {"period_type": "quarterly", "year": "2026", "period": "1"}
CHECK = {**QUARTER, "check_code": "RC_INPUT_VAT_MISMATCH"}
FINGERPRINT = "v1:0123456789abcdef"


def a_service(monkeypatch: pytest.MonkeyPatch, module: Any, name: str) -> AsyncMock:
  service = AsyncMock(return_value={"ok": True, "data": {"changed": True}})
  monkeypatch.setattr(module, name, service)
  return service


@pytest.fixture
def marked(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  return a_service(monkeypatch, check_review_service, "mark_vat_check_reviewed")


@pytest.fixture
def not_momsredovisning(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  return a_service(monkeypatch, momsredovisning_marks, "mark_not_momsredovisning")


async def review(books: Books, start: str, end: str, period_type: str = "yearly", **columns: Any) -> str:
  return await books.insert(
    "vat_check_reviews",
    **{
      "period_type": period_type,
      "period_start": start,
      "period_end": end,
      "check_code": "RC_BASIS_MISSING",
      "action": "reviewed",
      "fingerprint": FINGERPRINT,
      "source": "web",
      "actor": books.user_id,
      **columns,
    },
  )


@pytest.mark.parametrize("url", [REVIEWS, MARKS])
@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
async def test_401_when_not_authenticated(anonymous: httpx.AsyncClient, method: str, url: str) -> None:
  assert (await anonymous.request(method, url, params=CHECK)).status_code == 401


@pytest.mark.parametrize("url", [REVIEWS, MARKS])
@pytest.mark.parametrize("method", ["POST", "DELETE"])
async def test_403_for_a_viewer(client: httpx.AsyncClient, books: Books, method: str, url: str) -> None:
  await books.role("viewer")
  assert (await client.request(method, url, params=CHECK)).status_code == 403


@pytest.mark.parametrize("url", [REVIEWS, MARKS])
@pytest.mark.parametrize("wrong", [{"period_type": ""}, {"period": "5"}, {"fiscal_period_id": "2026"}])
async def test_400_for_a_period_the_cadence_does_not_have(client: httpx.AsyncClient, books: Books, url: str, wrong: dict[str, str]) -> None:
  assert (await client.get(url, params={**QUARTER, **wrong})).status_code == 400


class TestCheckReviews:
  async def test_lists_the_reviews_of_the_period_the_rakenskapsar_included(self, client: httpx.AsyncClient, books: Books) -> None:
    # Two räkenskapsår end in 2026: the id says which.
    await books.session.execute(text("DELETE FROM fiscal_periods WHERE id = :p"), {"p": books.period_id})
    await books.insert("fiscal_periods", name="2026", period_start="2026-10-01", period_end="2026-12-31")
    year = await books.insert("fiscal_periods", name="2025/2026", period_start="2025-10-19", period_end="2026-09-30")
    await review(books, "2025-10-19", "2026-09-30", note="Basbeloppet är bokat i A61")
    await review(books, "2026-01-01", "2026-03-31", "quarterly", check_code="RC_INPUT_VAT_MISMATCH")
    yearly = {"period_type": "yearly", "year": "2026", "period": "1", "fiscal_period_id": year}
    res = await client.get(REVIEWS, params=yearly)
    assert res.status_code == 200, res.text
    [found] = res.json()["data"]
    assert (found["check_code"], found["fingerprint"], found["note"], found["source"]) == (
      "RC_BASIS_MISSING",
      FINGERPRINT,
      "Basbeloppet är bokat i A61",
      "web",
    )
    # A colleague is named, not only numbered.
    assert found["reviewed_by"] == str(books.user_id)
    assert found["reviewed_by_label"]
    assert [r["check_code"] for r in (await client.get(REVIEWS, params=QUARTER)).json()["data"]] == ["RC_INPUT_VAT_MISMATCH"]

  @pytest.mark.parametrize("wrong", [{"check_code": "NOT_A_CHECK"}, {"expected_fingerprint": "deadbeef"}, {"note": "x" * 1001}, {"period": 5}])
  async def test_400_for_a_body_that_names_no_finding(self, client: httpx.AsyncClient, books: Books, marked: AsyncMock, wrong: dict[str, Any]) -> None:
    assert (await client.post(REVIEWS, json={**CHECK, **wrong})).status_code == 400
    marked.assert_not_awaited()

  @pytest.mark.parametrize(("code", "status"), [("VAT_CHECK_NOT_FOUND", 404), ("VAT_CHECK_NOT_REVIEWABLE", 409), ("VAT_CHECK_CHANGED", 409)])
  async def test_a_refusal_answers_its_code(self, client: httpx.AsyncClient, books: Books, marked: AsyncMock, code: str, status: int) -> None:
    marked.return_value = {"ok": False, "code": code}
    res = await client.post(REVIEWS, json=CHECK)
    assert (res.status_code, res.json()["error"]["code"]) == (status, code)

  async def test_records_the_review_in_the_persons_own_name_as_a_web_review(self, client: httpx.AsyncClient, books: Books, marked: AsyncMock) -> None:
    body = {"period_type": "yearly", "year": 2026, "period": 1, "fiscal_period_id": str(books.period_id), "check_code": "RC_BASIS_MISSING"}
    res = await client.post(REVIEWS, json={**body, "note": " Bokat i A61 ", "expected_fingerprint": FINGERPRINT})
    assert (res.status_code, res.json()) == (200, {"data": {"changed": True}})
    [call] = marked.await_args_list
    target = VatCheckReviewTarget(period_type="yearly", year=2026, period=1, check_code="RC_BASIS_MISSING", fiscal_period_id=str(books.period_id))
    assert call.args[1:] == (books.company_id, books.user_id, target)
    assert call.kwargs == {"note": "Bokat i A61", "expected_fingerprint": FINGERPRINT, "source": "web"}

  async def test_takes_the_review_back(self, client: httpx.AsyncClient, books: Books) -> None:
    assert (await client.delete(REVIEWS, params=QUARTER)).status_code == 400
    missing = await client.delete(REVIEWS, params=CHECK)
    assert (missing.status_code, missing.json()["error"]["code"]) == (404, "VAT_CHECK_REVIEW_NOT_FOUND")
    await review(books, "2026-01-01", "2026-03-31", "quarterly", check_code="RC_INPUT_VAT_MISMATCH", created_at="2026-04-01T08:00:00+00:00")
    res = await client.delete(REVIEWS, params=CHECK)
    assert res.json() == {
      "data": {"period": {"type": "quarterly", "start": "2026-01-01", "end": "2026-03-31"}, "check_code": "RC_INPUT_VAT_MISMATCH", "withdrawn": True}
    }
    assert (await client.get(REVIEWS, params=QUARTER)).json() == {"data": []}


class TestNotMomsredovisning:
  @pytest.mark.parametrize("body", [{}, {"journal_entry_id": "A158"}])
  async def test_400_without_a_verifikat(self, client: httpx.AsyncClient, books: Books, not_momsredovisning: AsyncMock, body: dict[str, str]) -> None:
    assert (await client.post(MARKS, json=body)).status_code == 400
    assert (await client.delete(MARKS, params=body)).status_code == 400
    not_momsredovisning.assert_not_awaited()

  @pytest.mark.parametrize("code", ["VAT_MARK_TAGGED_SETTLEMENT", "VAT_MARK_STORNO", "VAT_MARK_PERIOD_LOCKED", "VAT_MARK_PERIOD_FILED", "VAT_MARK_NOT_POSTED"])
  async def test_409_for_a_verifikat_that_cannot_be_marked(self, client: httpx.AsyncClient, books: Books, not_momsredovisning: AsyncMock, code: str) -> None:
    not_momsredovisning.return_value = {"ok": False, "code": code}
    res = await client.post(MARKS, json={"journal_entry_id": ENTRY_ID})
    assert (res.status_code, res.json()["error"]["code"]) == (409, code)

  async def test_404_for_a_verifikat_the_company_does_not_have(self, client: httpx.AsyncClient, books: Books) -> None:
    res = await client.post(MARKS, json={"journal_entry_id": ENTRY_ID})
    assert (res.status_code, res.json()["error"]["code"]) == (404, "JOURNAL_ENTRY_NOT_FOUND")

  @pytest.mark.usefixtures("accounted_sql")
  async def test_marks_lists_and_takes_back(self, client: httpx.AsyncClient, books: Books) -> None:
    await books.accounts(k2611="Utgående moms", k2650="Momsredovisning")
    entry = await books.verifikat("2026-03-31", ("2611", 250, 0), ("2650", 0, 250))
    unmarked = await client.delete(MARKS, params={"journal_entry_id": entry})
    assert (unmarked.status_code, unmarked.json()["error"]["code"]) == (404, "VAT_MARK_NOT_FOUND")

    res = await client.post(MARKS, json={"journal_entry_id": entry})
    assert (res.status_code, res.json()) == (200, {"data": {"journal_entry_id": entry, "marked": True, "changed": True}})
    listed = (await client.get(MARKS, params=QUARTER)).json()["data"]
    assert listed == [{"journal_entry_id": entry, "voucher_series": "A", "voucher_number": 1, "entry_date": "2026-03-31"}]
    assert (await client.get(MARKS, params={**QUARTER, "period": "2"})).json() == {"data": []}

    # The latest mark wins, and one transaction gives both the same time.
    await books.session.execute(text("SET LOCAL session_replication_role = replica"))
    await books.session.execute(text("UPDATE vat_momsredovisning_marks SET created_at = created_at - interval '1 day'"))
    await books.session.execute(text("SET LOCAL session_replication_role = origin"))
    back = await client.delete(MARKS, params={"journal_entry_id": entry})
    assert back.json() == {"data": {"journal_entry_id": entry, "marked": False, "changed": True}}
    assert (await client.get(MARKS, params=QUARTER)).json() == {"data": []}
