"""Port of src/lib/transactions/__tests__/direct-booking-settings.test.ts (3): the company's one-click switch as every
surface reads it (accounted#130), and the rule's say beside it (ruleReviewFlags, from propose.ts's suggestions)."""

from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.tests.banking.categorize_fakes import set_settings
from api.tests.banking.conftest import make_company
from api.transactions.direct_booking import rule_review_flags
from api.transactions.direct_booking_settings import read_direct_booking_settings
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.mark.asyncio
class TestReadDirectBookingSettings:
  async def test_reads_the_company_row_scoped_to_the_company(self, session: AsyncSession, company: UUID, user: User) -> None:
    other = await make_company(session, user)
    await set_settings(session, company, direct_booking_enabled=False)
    await set_settings(session, other, direct_booking_enabled=True)
    assert await read_direct_booking_settings(session, company) == {"enabled": False}
    assert await read_direct_booking_settings(session, other) == {"enabled": True}

  async def test_is_on_where_the_company_never_touched_it_no_settings_row_or_a_database_without_the_column(self, session: AsyncSession, company: UUID) -> None:
    assert await read_direct_booking_settings(session, uuid4()) == {"enabled": True}
    await session.execute(text("ALTER TABLE company_settings RENAME COLUMN direct_booking_enabled TO direct_booking_gone"))
    assert await read_direct_booking_settings(session, company) == {"enabled": True}

  async def test_answers_off_on_any_other_failure_a_booking_asks_once_more_never_once_less(self, session: AsyncSession, company: UUID) -> None:
    await session.execute(text("ALTER TABLE company_settings RENAME TO company_settings_gone"))
    assert await read_direct_booking_settings(session, company) == {"enabled": False}


class TestRuleReviewFlags:
  def test_an_imported_rule_is_unconfirmed_and_a_person_s_always_ask_is_kept(self) -> None:
    assert rule_review_flags({"source": "sie_import"}) == {"rule_always_review": False, "rule_import_unconfirmed": True}
    assert rule_review_flags({"source": "user_approved", "always_review": True}) == {"rule_always_review": True, "rule_import_unconfirmed": False}
