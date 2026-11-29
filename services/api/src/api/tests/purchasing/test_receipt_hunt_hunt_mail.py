"""Port of src/lib/receipt-hunt/__tests__/hunt-mail.test.ts (2): the mailbox leg's accounting of its own work, how many
purchases it could search at all and how many it did. A salary or tax run, which the search never looks for, is in
neither number.

The mail-search service (channels) is faked as the TS mocked it: configured, every search answering nothing. The
purchases are rows, dated a few days back so the real 12-month lookback keeps them.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.expenses.receipt_hunt import hunt, mail_intelligence
from api.mail import service as mail
from api.models.user import User
from api.tests.banking.conftest import insert_transaction
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TX_DATE = (datetime.now(UTC) - timedelta(days=5)).date()


@pytest.fixture
def searches(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  calls: list[dict[str, Any]] = []

  async def search(company_id: str, query: dict[str, Any]) -> list[dict[str, Any]]:
    calls.append(query)
    return []

  async def no_documents(*args: Any, **kwargs: Any) -> list[Any]:
    return []

  monkeypatch.setattr(mail, "mail_search_is_configured", lambda: True)
  monkeypatch.setattr(mail, "search_mail", search)
  monkeypatch.setattr(mail, "mail_search_failure_count", lambda: 0)
  monkeypatch.setattr(mail, "release_mail_search_cache", lambda: None)
  monkeypatch.setattr(mail_intelligence, "extract_mail_documents", no_documents)
  return calls


async def purchase(session: AsyncSession, company: UUID, user: User, description: str, amount: int) -> None:
  await insert_transaction(session, company, user.id, amount=Decimal(amount), tx_date=TX_DATE, description=description, amount_sek=Decimal(amount))


class TestHuntCompanyMailLeg:
  async def test_leaves_salary_and_tax_runs_out_of_what_can_be_searched_and_searches_the_largest_first(
    self, session: AsyncSession, company: UUID, user: User, searches: list[dict[str, Any]]
  ) -> None:
    await purchase(session, company, user, "LÖN SEPTEMBER", -45000)
    await purchase(session, company, user, "Skatteverket 16556", -30000)
    await purchase(session, company, user, "CLAS OHLSON", -2400)
    await purchase(session, company, user, "CIRCLE K 421", -900)
    await purchase(session, company, user, "SPOTIFY", -129)

    result = await hunt.hunt_company(session, str(company), "run-1", {"searchMail": True, "mailSearchLimit": 2})

    assert result["candidates"] == 5
    summary = result.get("mail")
    assert summary is not None
    assert (summary["searchable"], summary["searched"]) == (3, 2)
    # The two largest searchable purchases, never the salary or the tax run.
    assert [q["amount"] for q in searches] == [2400, 900]

  async def test_reports_nothing_searchable_when_every_purchase_is_a_salary_or_tax_run(
    self, session: AsyncSession, company: UUID, user: User, searches: list[dict[str, Any]]
  ) -> None:
    await purchase(session, company, user, "LÖN SEPTEMBER", -45000)

    result = await hunt.hunt_company(session, str(company), "run-1", {"searchMail": True})

    summary = result.get("mail")
    assert summary is not None
    assert (summary["searchable"], summary["searched"]) == (0, 0)
    assert searches == []
