"""The refusals of the two RPCs the bank feed service hands its rows to: finalize_open_payments_consent
(api.transactions.bank_feed_finalize) and supersede_enable_banking_connection (api.cash_accounts.supersession). The service's
own tests run their happy paths; the ported pg suite (tests/pg/bank-aggregator.pg.test.ts) is banking.tests.04's."""

from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.cash_accounts.supersession import supersede_enable_banking_connection
from api.models.user import User
from api.tests.banking.bank_feed_service_world import World, stored
from api.tests.banking.conftest import set_role
from api.tests.banking.pg_world import refusal
from api.transactions.service import finalize_open_payments_consent
from sqlalchemy.ext.asyncio import AsyncSession

EXPIRES = "2027-04-10T21:59:59Z"
ACCOUNT = stored(balance=12.5)

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def world(session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch) -> World:
  return await World.create(session, user, company, monkeypatch)


def finalize(world: World, *, consent: str = "consent-1", accounts: Any = None, connection: str | None = None, user: Any = None) -> Any:
  ids = (str(world.company), str(user or world.user), connection or world.connection_id)
  return finalize_open_payments_consent(world.session, *ids, consent, EXPIRES, [ACCOUNT] if accounts is None else accounts)


class TestFinalize:
  @pytest.mark.parametrize(
    "accounts",
    [
      pytest.param([{**ACCOUNT, "currency": "sek"}], id="currency"),
      pytest.param([{**ACCOUNT, "enabled": "true"}], id="enabled"),
      pytest.param([{**ACCOUNT, "uid": ""}], id="uid"),
      pytest.param([ACCOUNT, ACCOUNT], id="duplicate uid"),
    ],
  )
  async def test_refuses_malformed_accounts(self, world: World, accounts: list[Any]) -> None:
    await world.add()
    refused = await refusal(world.session, finalize(world, accounts=accounts))
    assert (refused.message, refused.code) == ("BANK_CONSENT_INPUT_INVALID", "22023")

  async def test_refuses_a_viewer_another_companys_or_aggregators_row_and_a_consent_that_moved_on(self, world: World) -> None:
    await world.add()
    stale = await refusal(world.session, finalize(world, consent="consent-0"))
    assert (stale.message, stale.code) == ("BANK_CONSENT_CHANGED", "PT409")
    enable_banking = await world.enable_banking()
    for unknown in (str(uuid4()), enable_banking):
      missing = await refusal(world.session, finalize(world, connection=unknown))
      assert (missing.message, missing.code) == ("BANK_CONNECTION_NOT_FOUND", "P0002")
    await set_role(world.session, world.company, world.user, "viewer")
    denied = await refusal(world.session, finalize(world))
    assert (denied.message, denied.code) == ("BANK_CONSENT_ACTOR_DENIED", "42501")
    await set_role(world.session, world.company, world.user, "owner")
    await world.add(status="error")
    assert (await refusal(world.session, finalize(world))).message == "BANK_CONSENT_CHANGED"

  async def test_finalizes_once_and_takes_no_selection_or_scope_from_the_caller(self, world: World) -> None:
    await world.add(consent_attempt=None)
    given = {**ACCOUNT, "ledger_account": "1935", "dedup_scope": "theirs", "claimed_by_company_id": "x", "deselected_elsewhere": True}
    first = await finalize(world, accounts=[given])
    assert first == {"connection_id": world.connection_id, "accounts": [ACCOUNT], "superseded": [], "already_finalized": False}
    assert (await world.row())["consent_attempt"] is None
    again = await finalize(world, accounts=[stored("ACC009")])
    assert again == {**first, "already_finalized": True}

  async def test_adopts_no_scope_when_earlier_feeds_disagree(self, world: World) -> None:
    await world.enable_banking([stored("eb-1", dedup_scope="a")])
    await world.enable_banking([stored("eb-2", dedup_scope="b")], session_id="eb-2")
    await world.add()
    assert "dedup_scope" not in (await finalize(world))["accounts"][0]


class TestSupersedeEnableBanking:
  async def rows(self, world: World, **old: Any) -> tuple[str, str]:
    return await world.add(status="active", accounts_data=[ACCOUNT]), await world.enable_banking([stored("eb-1", dedup_scope="legacy")], **old)

  def handover(self, world: World, new: str, old: str) -> Any:
    return supersede_enable_banking_connection(world.session, world.company, world.user, new, old)

  async def test_carries_the_old_scope_and_answers_what_moved(self, world: World) -> None:
    new, old = await self.rows(world)
    assert await self.handover(world, new, old) == {
      "superseded": [{"id": old, "session_id": "eb-sess"}],
      "accounts": [{**ACCOUNT, "dedup_scope": "legacy"}],
      "moved_transactions": 0,
      "released_cash_accounts": 0,
    }
    assert (await world.row(old))["superseded_at"] is not None
    assert (await refusal(world.session, self.handover(world, new, old))).message == "BANK_CONFIGURATION_CHANGED"

  @pytest.mark.parametrize(
    "pick",
    [
      pytest.param(lambda new, old: (new, new), id="the same row"),
      pytest.param(lambda new, old: (old, new), id="the wrong way round"),
    ],
  )
  async def test_refuses_rows_that_are_not_a_switch(self, world: World, pick: Callable[[str, str], tuple[str, str]]) -> None:
    new, old = await self.rows(world)
    refused = await refusal(world.session, self.handover(world, *pick(new, old)))
    assert (refused.message, refused.code) == ("BANK_CONFIGURATION_CHANGED", "PT409")

  async def test_refuses_a_viewer_a_missing_row_and_scopes_that_disagree(self, world: World) -> None:
    new, old = await self.rows(world)
    missing = await refusal(world.session, self.handover(world, new, str(uuid4())))
    assert (missing.message, missing.code) == ("BANK_CONNECTION_NOT_FOUND", "P0002")
    disagreeing = await world.enable_banking([stored("a", dedup_scope="a"), stored("b", dedup_scope="b")], session_id="eb-2")
    assert (await refusal(world.session, self.handover(world, new, disagreeing))).message == "BANK_SUPERSEDE_SCOPE_AMBIGUOUS"
    await set_role(world.session, world.company, world.user, "viewer")
    denied = await refusal(world.session, self.handover(world, new, old))
    assert (denied.message, denied.code) == ("BANK_SUPERSEDE_ACTOR_DENIED", "42501")
