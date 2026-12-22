"""The "Skicka aldrig" marks of a customer card:

- src/app/api/customers/[id]/collections-exclusion/__tests__/route.test.ts (6 cases)
- src/app/api/customers/[id]/reminders-exclusion/__tests__/route.test.ts (4 cases)

The collections gate (flags, pilot list, paid capability) is invoicing's: a fake with the TS answers stands in for
api.invoices.collections' stubs until it lands.
"""

from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.common.errors import error_response_from_code
from api.invoices import collections
from api.models.user import User
from api.tests.parties.conftest import anonymous, as_viewer, insert_customer, row
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

# The shape of a uuid, but version 9: z.uuid() refuses it.
NOT_RFC_UUID = "11111111-1111-9111-8111-111111111111"

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def customer(session: AsyncSession, company: UUID, user: User) -> UUID:
  return await insert_customer(session, company, user.id)


@pytest_asyncio.fixture
async def other_customer(session: AsyncSession, user: User, company: UUID) -> UUID:
  """A customer of a company the user is no member of."""
  stranger = User(auth0_sub=f"auth0|{uuid4().hex}", email=f"{uuid4().hex}@other.test")
  session.add(stranger)
  await session.flush()
  return await insert_customer(session, await make_company(session, stranger), stranger.id)


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
  """The start gate: closed with a registry code, or open (None). `paths` holds the start paths asked for."""
  state: dict[str, Any] = {"code": None, "paths": []}

  async def route_gate(ctx: Any, path: str, env: Any) -> Any:
    state["paths"].append((path, env))
    return error_response_from_code(state["code"], ctx.log, request_id=ctx.request_id) if state["code"] else None

  monkeypatch.setattr(collections, "read_collections_env", lambda: "env")
  monkeypatch.setattr(collections, "collections_route_gate", route_gate)
  return state


class TestCollectionsExclusion:
  @pytest.fixture
  def url(self) -> Callable[[Any], str]:
    return lambda customer_id: f"/customers/{customer_id}/collections-exclusion"

  async def test_answers_401_without_a_session(self, app: FastAPI, session: AsyncSession, customer: UUID, url: Callable[[Any], str]) -> None:
    assert (await anonymous(app, "PATCH", url(customer), json={"excluded": True})).status_code == 401

  async def test_answers_403_for_a_viewer_and_writes_nothing(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, customer: UUID, gate: dict[str, Any], url: Callable[[Any], str]
  ) -> None:
    await as_viewer(session, company, user)
    assert (await client.patch(url(customer), json={"excluded": True})).status_code == 403
    assert (await row(session, "customers", customer))["collections_excluded"] is False

  async def test_answers_400_for_a_bad_id_or_body(
    self, client: httpx.AsyncClient, session: AsyncSession, customer: UUID, gate: dict[str, Any], url: Callable[[Any], str]
  ) -> None:
    for bad in ("not-a-uuid", NOT_RFC_UUID):
      res = await client.patch(url(bad), json={"excluded": True})
      assert (res.status_code, res.json()["error"]["code"]) == (400, "VALIDATION_ERROR")
    assert (await client.patch(url(customer), json={"excluded": "yes"})).status_code == 400
    assert (await client.patch(url(customer), json={})).status_code == 400
    assert (await row(session, "customers", customer))["collections_excluded"] is False

  @pytest.mark.parametrize(("code", "status"), [("COLLECTIONS_DISABLED", 503), ("COLLECTIONS_CAPABILITY_BLOCKED", 403)])
  async def test_answers_503_while_collections_is_dark_and_403_without_the_paid_capability(
    self, client: httpx.AsyncClient, session: AsyncSession, customer: UUID, gate: dict[str, Any], url: Callable[[Any], str], code: str, status: int
  ) -> None:
    gate["code"] = code
    assert (await client.patch(url(customer), json={"excluded": True})).status_code == status
    assert gate["paths"] == [("customer_exclusion", "env")]
    assert (await row(session, "customers", customer))["collections_excluded"] is False

  async def test_answers_404_for_a_customer_of_another_company_and_leaves_it_alone(
    self, client: httpx.AsyncClient, session: AsyncSession, other_customer: UUID, gate: dict[str, Any], url: Callable[[Any], str]
  ) -> None:
    assert (await client.patch(url(other_customer), json={"excluded": True})).status_code == 404
    assert (await row(session, "customers", other_customer))["collections_excluded"] is False

  async def test_marks_the_customer_and_lifts_it_again(
    self, client: httpx.AsyncClient, session: AsyncSession, customer: UUID, gate: dict[str, Any], url: Callable[[Any], str]
  ) -> None:
    for excluded in (True, False):
      res = await client.patch(url(customer), json={"excluded": excluded})
      assert (res.status_code, res.json()) == (200, {"data": {"id": str(customer), "collections_excluded": excluded}})
      assert (await row(session, "customers", customer))["collections_excluded"] is excluded


class TestRemindersExclusion:
  @pytest.fixture
  def url(self) -> Callable[[Any], str]:
    return lambda customer_id: f"/customers/{customer_id}/reminders-exclusion"

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, session: AsyncSession, customer: UUID, url: Callable[[Any], str]) -> None:
    assert (await anonymous(app, "PATCH", url(customer), json={"excluded": True})).status_code == 401

  async def test_returns_400_for_a_bad_id_or_body(self, client: httpx.AsyncClient, customer: UUID, url: Callable[[Any], str]) -> None:
    for bad in ("nope", NOT_RFC_UUID):
      res = await client.patch(url(bad), json={"excluded": True})
      assert (res.status_code, res.json()["error"]["code"]) == (400, "VALIDATION_ERROR")
    assert (await client.patch(url(customer), json={"excluded": "yes"})).status_code == 400

  async def test_returns_404_for_another_companys_customer(
    self, client: httpx.AsyncClient, session: AsyncSession, other_customer: UUID, url: Callable[[Any], str]
  ) -> None:
    assert (await client.patch(url(other_customer), json={"excluded": True})).status_code == 404
    assert (await row(session, "customers", other_customer))["reminders_excluded"] is False

  async def test_marks_the_customer_and_only_that_one(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, customer: UUID, url: Callable[[Any], str]
  ) -> None:
    neighbour = await insert_customer(session, company, user.id)
    for excluded in (True, False):
      res = await client.patch(url(customer), json={"excluded": excluded})
      assert (res.status_code, res.json()) == (200, {"data": {"id": str(customer), "reminders_excluded": excluded}})
      assert (await row(session, "customers", customer))["reminders_excluded"] is excluded
    assert (await row(session, "customers", neighbour))["reminders_excluded"] is False
