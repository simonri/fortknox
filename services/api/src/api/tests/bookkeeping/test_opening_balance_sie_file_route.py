"""Port of src/app/api/bookkeeping/fiscal-periods/[id]/opening-balance-review/sie-file/__tests__/route.test.ts (17 with
its it.each): the ingående balanser the year's own SIE file stated (crm#1099). The file's reader, the IB service and the
review's sign-off are the import module's and stubbed here; the TS mocked the same. The year is a real row."""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.models.user import User
from api.sie import service as sie
from api.tests.bookkeeping.conftest import anonymous, answers, error_code, insert_period
from api.tests.fixtures.pg import Seeded, insert_posted_journal_entry
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TOKEN = "22222222-2222-4222-8222-222222222222"
ENTRY = "33333333-3333-4333-8333-333333333333"
FILE = {
  "import_id": "import-1",
  "filename": "2019.SE",
  "lines": [
    {"account_number": "1930", "debit_amount": 100, "credit_amount": 0},
    {"account_number": "2099", "debit_amount": 0, "credit_amount": 100},
  ],
  "total_debit": 100,
  "total_credit": 100,
}
BOOKED = OperationOutcome(ok=True, created=True, data={"journal_entry_id": ENTRY, "voucher_series": "A", "voucher_number": 1, "lines_created": 2})


class Refused(Exception):
  sqlstate = "40001"


def url(period_id: Any) -> str:
  return f"/bookkeeping/fiscal-periods/{period_id}/opening-balance-review/sie-file"


@pytest_asyncio.fixture
async def year(session: AsyncSession, user: User, company: UUID) -> UUID:
  """2019, with an open review."""
  period = await insert_period(session, company, user.id, "2019-01-01", "2019-12-31", name="2019")
  import_id = uuid4()
  await session.execute(
    text("""INSERT INTO sie_imports (id, company_id, user_id, filename, file_hash, sie_type, status)
            VALUES (:i, :c, :u, '2019.SE', md5(gen_random_uuid()::text), 4, 'completed')"""),
    {"i": import_id, "c": company, "u": user.id},
  )
  await session.execute(
    text("""UPDATE fiscal_periods SET opening_balance_review_token = :t, opening_balance_review_import_id = :i, opening_balance_review_reason = 'import'
            WHERE id = :p"""),
    {"t": UUID(TOKEN), "i": import_id, "p": period},
  )
  return period


@pytest.fixture
def read_file(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
  return answers(monkeypatch, sie, "read_sie_file_opening_balance", FILE)


@pytest.fixture
def previous_booked(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
  return answers(monkeypatch, sie, "previous_year_has_bookkeeping", False)


@pytest.fixture
def set_balances(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
  return answers(monkeypatch, sie, "set_opening_balances", BOOKED)


@pytest.fixture
def signed_off(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
  return answers(monkeypatch, sie, "acknowledge_sie_opening_balance_review")


type Calls = list[tuple[Any, ...]]


class TestPreview:
  async def test_requires_authentication(self, app: FastAPI, read_file: Calls) -> None:
    assert (await anonymous(app, "GET", url(uuid4()))).status_code == 401
    assert read_file == []

  async def test_rejects_a_malformed_year_id(self, client: httpx.AsyncClient, company: UUID, read_file: Calls) -> None:
    assert (await client.get(url("bad"))).status_code == 400
    assert read_file == []

  async def test_previews_the_stored_lines_of_the_active_company_only(
    self, client: httpx.AsyncClient, company: UUID, year: UUID, read_file: Calls, previous_booked: Calls
  ) -> None:
    res = await client.get(url(year))
    assert res.status_code == 200
    assert res.json() == {"data": {**FILE, "previous_year_booked": False}}
    assert read_file == [(company, str(year))]
    assert previous_booked == [(company, "2019-01-01")]

  async def test_answers_null_when_no_import_stored_an_ib_for_the_year(
    self, client: httpx.AsyncClient, year: UUID, previous_booked: Calls, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    answers(monkeypatch, sie, "read_sie_file_opening_balance", None)
    assert (await client.get(url(year))).json() == {"data": None}

  async def test_answers_null_for_a_year_outside_the_company_without_reading_the_file(
    self, client: httpx.AsyncClient, other_company_period: UUID, read_file: Calls
  ) -> None:
    assert (await client.get(url(other_company_period))).json() == {"data": None}
    assert read_file == []

  async def test_says_when_the_year_before_is_booked_again_with_or_without_a_stored_ib(
    self, client: httpx.AsyncClient, year: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    answers(monkeypatch, sie, "previous_year_has_bookkeeping", True)
    answers(monkeypatch, sie, "read_sie_file_opening_balance", FILE, None)
    assert (await client.get(url(year))).json()["data"]["previous_year_booked"] is True
    empty = {"import_id": None, "filename": None, "lines": [], "total_debit": 0, "total_credit": 0}
    assert (await client.get(url(year))).json() == {"data": {**empty, "previous_year_booked": True}}


class TestBook:
  async def test_requires_authentication(self, app: FastAPI, set_balances: Calls) -> None:
    assert (await anonymous(app, "POST", url(uuid4()), json={"reviewToken": TOKEN})).status_code == 401
    assert set_balances == []

  async def test_refuses_members_who_cannot_sign_off_the_review(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, year: UUID, set_balances: Calls
  ) -> None:
    await session.execute(text("UPDATE company_members SET role = 'member' WHERE company_id = :c AND user_id = :u"), {"c": company, "u": user.id})
    assert (await client.post(url(year), json={"reviewToken": TOKEN})).status_code == 403
    assert set_balances == []

  async def test_rejects_malformed_input_before_reading_anything(self, client: httpx.AsyncClient, year: UUID, set_balances: Calls) -> None:
    assert (await client.post(url(year), json={"reviewToken": "bad"})).status_code == 400
    assert (await client.post(url(year), json={"reviewToken": TOKEN, "lines": []})).status_code == 400
    assert (await client.post(url("bad"), json={"reviewToken": TOKEN})).status_code == 400
    assert set_balances == []

  async def test_answers_404_for_a_year_outside_the_company(self, client: httpx.AsyncClient, other_company_period: UUID) -> None:
    res = await client.post(url(other_company_period), json={"reviewToken": TOKEN})
    assert (res.status_code, error_code(res)) == (404, "OB_PERIOD_NOT_FOUND")

  async def test_refuses_a_renewed_review_with_409(self, client: httpx.AsyncClient, year: UUID, set_balances: Calls) -> None:
    res = await client.post(url(year), json={"reviewToken": "44444444-4444-4444-8444-444444444444"})
    assert (res.status_code, error_code(res)) == (409, "OB_REVIEW_CHANGED")
    assert set_balances == []

  async def test_refuses_a_year_that_has_an_ib_by_now_with_409(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, year: UUID, set_balances: Calls
  ) -> None:
    entry = await insert_posted_journal_entry(
      session, Seeded(user.id, company, year), voucher_number=1, entry_date=date(2019, 1, 1), source_type="opening_balance"
    )
    await session.execute(text("UPDATE fiscal_periods SET opening_balance_entry_id = :e WHERE id = :p"), {"e": entry, "p": year})
    res = await client.post(url(year), json={"reviewToken": TOKEN})
    assert (res.status_code, error_code(res)) == (409, "OB_REVIEW_CHANGED")
    assert set_balances == []

  async def test_refuses_with_409_once_the_year_before_is_imported_again_booking_nothing(
    self, client: httpx.AsyncClient, company: UUID, year: UUID, set_balances: Calls, signed_off: Calls, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    asked = answers(monkeypatch, sie, "previous_year_has_bookkeeping", True)
    res = await client.post(url(year), json={"reviewToken": TOKEN})
    assert (res.status_code, error_code(res)) == (409, "OB_PREVIOUS_YEAR_BOOKED")
    assert asked == [(company, "2019-01-01")]
    assert set_balances == signed_off == []

  async def test_answers_404_when_no_import_stored_an_ib_for_the_year(
    self, client: httpx.AsyncClient, year: UUID, previous_booked: Calls, set_balances: Calls, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    answers(monkeypatch, sie, "read_sie_file_opening_balance", None)
    res = await client.post(url(year), json={"reviewToken": TOKEN})
    assert (res.status_code, error_code(res)) == (404, "OB_SIE_FILE_MISSING")
    assert set_balances == []

  async def test_passes_a_refusal_from_the_opening_balance_service_through_without_signing_off(
    self, client: httpx.AsyncClient, year: UUID, read_file: Calls, previous_booked: Calls, signed_off: Calls, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    answers(monkeypatch, sie, "set_opening_balances", OperationOutcome(ok=False, code="OB_UNBALANCED", details={"diff": 75}))
    res = await client.post(url(year), json={"reviewToken": TOKEN})
    assert (res.status_code, error_code(res)) == (400, "OB_UNBALANCED")
    assert signed_off == []

  async def test_books_the_stored_lines_through_the_service_and_signs_off_with_the_new_verifikat(
    self,
    client: httpx.AsyncClient,
    user: User,
    company: UUID,
    year: UUID,
    read_file: Calls,
    previous_booked: Calls,
    set_balances: Calls,
    signed_off: Calls,
  ) -> None:
    res = await client.post(url(year), json={"reviewToken": TOKEN})
    assert res.status_code == 200
    assert res.json() == {"data": {"journal_entry_id": ENTRY, "voucher_series": "A", "voucher_number": 1, "reviewed": True}}
    [(company_id, user_id, _log, input_)] = set_balances
    assert (company_id, user_id) == (company, user.id)
    assert input_ == {"fiscal_period_id": str(year), "lines": FILE["lines"], "description": "Ingående balanser från SIE-filen 2019.SE"}
    assert signed_off == [(company, year, user.id, TOKEN, ENTRY)]

  async def test_keeps_the_booked_ib_when_the_sign_off_is_refused_and_says_so(
    self, client: httpx.AsyncClient, year: UUID, read_file: Calls, previous_booked: Calls, set_balances: Calls, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    answers(monkeypatch, sie, "acknowledge_sie_opening_balance_review", Refused("Opening balance review changed"))
    res = await client.post(url(year), json={"reviewToken": TOKEN})
    assert res.status_code == 200
    assert res.json()["data"]["reviewed"] is False
