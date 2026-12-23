"""Port of src/app/api/bookkeeping/journal-entries/__tests__/route.bank-link.test.ts (bookkeeping.delta.03): the voucher
form's door hands a posted typed verifikat to the bank matcher (api.reconciliation.voucher_bank_link, tested there), so
the open bank row it books is linked instead of staying under Att bokföra (crm#1958). Here only when the door asks, and
with what. The verifikat is posted by the real engine; the matcher is replaced, as the TS mocked it.
"""

from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.bookkeeping import engine
from api.models.user import User
from api.reconciliation import voucher_bank_link
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.bookkeeping.journal_fixtures import Calls, ledger, replace
from api.tests.fixtures.pg import Seeded
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/bookkeeping/journal-entries"


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)


@pytest_asyncio.fixture
async def s(session: AsyncSession, user: User, company: UUID) -> Seeded:
  return await ledger(session, user, company, "2890")


@pytest.fixture
def link(monkeypatch: pytest.MonkeyPatch) -> Calls:
  return replace(monkeypatch, voucher_bank_link, "link_open_bank_rows_to_voucher", returns={"linked": 1, "suggested": 0})


def bank_payment(s: Seeded) -> dict[str, Any]:
  """A bank payment of a card debt, typed by hand after its bank booking was reversed."""
  return {
    "fiscal_period_id": str(s.fiscal_period_id),
    "entry_date": "2026-09-01",
    "description": "Bank till kortskuld",
    "lines": [
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 61.25},
      {"account_number": "2890", "debit_amount": 61.25, "credit_amount": 0},
    ],
  }


class TestCreateMeetsItsBankRow:
  async def test_hands_the_posted_verifikat_its_date_and_its_lines_to_the_bank_matcher(self, client: httpx.AsyncClient, s: Seeded, link: Calls) -> None:
    res = await client.post(URL, json=bank_payment(s))
    assert res.status_code == 200
    entry_id = res.json()["data"]["id"]
    assert len(link.args) == 1
    _, company_id, user_id, voucher, _log = link.args[0]
    assert (company_id, user_id) == (s.company_id, s.user_id)
    assert (voucher["journal_entry_id"], voucher["entry_date"]) == (entry_id, "2026-09-01")
    assert [line["account_number"] for line in voucher["lines"]] == ["1930", "2890"]

  async def test_leaves_a_draft_alone_it_meets_its_row_when_it_is_committed(self, client: httpx.AsyncClient, s: Seeded, link: Calls) -> None:
    res = await client.post(f"{URL}?as_draft=true", json=bank_payment(s))
    assert res.status_code == 200
    assert res.json()["data"]["status"] == "draft"
    assert link.args == []

  async def test_asks_nothing_of_the_matcher_when_the_verifikat_was_not_posted(
    self, client: httpx.AsyncClient, s: Seeded, link: Calls, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replace(monkeypatch, engine, "create_journal_entry", raises=Exception("period locked"))
    res = await client.post(URL, json=bank_payment(s))
    assert res.status_code == 400
    assert link.args == []
