"""What GET /dashboard/context answers the /chat pages from ASSISTANT_CHAT_ENABLED and the companies that keep the chat: the
environment cases of src/app/(dashboard)/chat/__tests__/pages.test.ts. The pages' half is apps/web's
routes/_app/-chat-routes.test.tsx."""

import httpx
import pytest
from api.settings import settings
from api.tests.fixtures.pg import Seeded

pytestmark = pytest.mark.asyncio

KEEPS_IT = "another-company, {}"


@pytest.fixture(autouse=True)
def switch(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
  for name in ("ASSISTANT_CHAT_ENABLED", "ASSISTANT_CHAT_COMPANY_IDS", "ASSISTANT_CHAT_UNTIL"):
    monkeypatch.setattr(settings, name, "")
  return monkeypatch


async def chat_of(client: httpx.AsyncClient) -> tuple[bool, str | None]:
  context = (await client.get("/dashboard/context")).json()["companyContext"]
  return context["assistantChatEnabled"], context["assistantChatUntil"]


@pytest.mark.parametrize("value", ["", "true", "later"])
async def test_the_chat_is_on_unless_switched_off(client: httpx.AsyncClient, tenant: Seeded, switch: pytest.MonkeyPatch, value: str) -> None:
  switch.setattr(settings, "ASSISTANT_CHAT_ENABLED", value)
  assert await chat_of(client) == (True, None)


@pytest.mark.parametrize("value", ["false", "0", "off", "no", "OFF"])
async def test_switched_off_it_is_off_and_names_the_last_day_when_one_is_set(
  client: httpx.AsyncClient, tenant: Seeded, switch: pytest.MonkeyPatch, value: str
) -> None:
  switch.setattr(settings, "ASSISTANT_CHAT_ENABLED", value)
  assert await chat_of(client) == (False, None)
  switch.setattr(settings, "ASSISTANT_CHAT_UNTIL", "2099-01-31")
  assert await chat_of(client) == (False, "2099-01-31")


async def test_a_company_that_keeps_the_chat_has_it_through_the_last_day(client: httpx.AsyncClient, tenant: Seeded, switch: pytest.MonkeyPatch) -> None:
  switch.setattr(settings, "ASSISTANT_CHAT_ENABLED", "false")
  switch.setattr(settings, "ASSISTANT_CHAT_COMPANY_IDS", KEEPS_IT.format(str(tenant.company_id).upper()))
  switch.setattr(settings, "ASSISTANT_CHAT_UNTIL", "2099-01-31")
  assert await chat_of(client) == (True, "2099-01-31")


async def test_it_loses_the_chat_the_day_after_the_last_day(client: httpx.AsyncClient, tenant: Seeded, switch: pytest.MonkeyPatch) -> None:
  switch.setattr(settings, "ASSISTANT_CHAT_ENABLED", "false")
  switch.setattr(settings, "ASSISTANT_CHAT_COMPANY_IDS", KEEPS_IT.format(tenant.company_id))
  switch.setattr(settings, "ASSISTANT_CHAT_UNTIL", "2000-01-31")
  assert (await chat_of(client))[0] is False


async def test_a_company_that_is_not_on_the_list_gets_nothing(client: httpx.AsyncClient, tenant: Seeded, switch: pytest.MonkeyPatch) -> None:
  switch.setattr(settings, "ASSISTANT_CHAT_ENABLED", "false")
  switch.setattr(settings, "ASSISTANT_CHAT_COMPANY_IDS", "another-company")
  assert (await chat_of(client))[0] is False
