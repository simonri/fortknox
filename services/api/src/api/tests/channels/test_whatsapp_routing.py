"""Port of src/extensions/general/whatsapp-inbox/__tests__/routing.test.ts, on Postgres."""

from uuid import UUID

import pytest
from api.tests.channels.list_question_harness import Desk
from api.tests.channels.whatsapp_harness import ago
from api.whatsapp.routing import RoutedCompany, resolve_routed_company

pytestmark = pytest.mark.asyncio


class TestResolveRoutedCompany:
  async def routed(self, desk: Desk, *, default: str | None = None, pin: str | None = None, pin_hours: float = 1) -> RoutedCompany | str | None:
    await desk.set_link(default_company_id=default)
    context = {"pin_expires_at": ago(hours=-pin_hours).isoformat()} if pin else {}
    await desk.conversation(context, company_id=pin)
    before = await desk.linked.conversation_row()
    result = await resolve_routed_company(desk.session, await desk.link(), await desk.conv())
    # The routing writes nothing.
    assert await desk.linked.conversation_row() == before
    return result

  async def test_a_person_in_two_companies_is_routed_nowhere_without_a_pin_or_a_default(self, desk: Desk) -> None:
    assert await self.routed(desk) is None

  async def test_a_person_in_two_companies_is_routed_to_the_default_company(self, desk: Desk) -> None:
    assert await self.routed(desk, default=desk.other) == RoutedCompany(UUID(desk.other), "default")

  async def test_a_live_pin_wins_over_the_default_company(self, desk: Desk) -> None:
    assert await self.routed(desk, default=desk.other, pin=desk.company) == RoutedCompany(UUID(desk.company), "pin")

  async def test_an_expired_pin_is_passed_by(self, desk: Desk) -> None:
    assert await self.routed(desk, default=desk.other, pin=desk.company, pin_hours=-1) == RoutedCompany(UUID(desk.other), "default")

  async def test_a_pin_and_a_default_the_person_is_no_longer_a_member_of_are_passed_by(self, desk: Desk) -> None:
    await desk.role(None)
    assert await self.routed(desk, default=desk.company, pin=desk.company) == RoutedCompany(UUID(desk.other), "single")

  async def test_a_person_with_one_company_is_routed_there_without_a_conversation(self, desk: Desk) -> None:
    await desk.one_company()
    assert await resolve_routed_company(desk.session, await desk.link(), None) == RoutedCompany(UUID(desk.company), "single")

  async def test_neither_an_archived_company_nor_an_invoicing_only_membership_counts(self, desk: Desk) -> None:
    await desk.archive(desk.other)
    assert await self.routed(desk, default=desk.other) == RoutedCompany(UUID(desk.company), "single")
    await desk.role("invoicer")
    await desk.set_link(default_company_id=desk.company)
    assert await resolve_routed_company(desk.session, await desk.link(), await desk.conv()) is None

  async def test_unreadable_memberships_are_a_transient_error(self, desk: Desk) -> None:
    desk.unreadable("read_receipt_companies")
    assert await self.routed(desk) == "transient_error"
