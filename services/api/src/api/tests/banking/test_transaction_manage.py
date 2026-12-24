"""refresh_transaction_exchange_rate (api.transactions.manage): the SEK amount is rounded on the decimals, as PostgreSQL's
round(amount * rate, 2), not on the double product. No case of Accounted's suite covers it."""

from datetime import date
from decimal import Decimal
from uuid import UUID

import pytest
from api.common.logger import create_logger
from api.models.user import User
from api.tests.banking.conftest import insert_transaction
from api.transactions import manage
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class TestRefreshExchangeRate:
  @pytest.mark.parametrize(("amount", "sek"), [("30", "328.37"), ("-30", "-328.37")])
  async def test_rounds_a_half_ore_away_from_zero(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch, amount: str, sek: str
  ) -> None:
    async def rate(*_: object) -> dict[str, object]:
      return {"currency": "EUR", "rate": Decimal("10.9455"), "date": "2026-06-11"}

    monkeypatch.setattr(manage, "fetch_exchange_rate", rate)
    tx = await insert_transaction(session, company, user.id, amount=Decimal(amount), currency="EUR")
    ctx = manage.OperationContext(session=session, company_id=company, user_id=user.id, log=create_logger("test"))
    outcome = await manage.refresh_transaction_exchange_rate(ctx, str(tx))
    assert outcome.ok
    assert outcome.data["refreshed"] is True
    assert Decimal(outcome.data["transaction"]["amount_sek"]) == Decimal(sek)
    assert outcome.data["transaction"]["exchange_rate_date"] == date(2026, 6, 11)
