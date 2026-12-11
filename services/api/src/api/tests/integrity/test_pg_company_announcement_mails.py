"""Port of tests/pg/company-announcement-mails.pg.test.ts: migration 20261110030500 drops the send log of the removed
one-time announcement mail (20261109180000). The operator does not want automated announcements to customers; the
table must not come back."""

import pytest
from api.tests.fixtures.pg import scalar
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class TestCompanyAnnouncementMails:
  async def test_no_longer_exists(self, session: AsyncSession) -> None:
    assert await scalar(session, "SELECT to_regclass('public.company_announcement_mails')::text") is None
