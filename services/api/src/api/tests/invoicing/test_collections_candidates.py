"""Port of src/lib/collections/__tests__/candidates.test.ts, and the cases of src/app/api/collections/candidates/__tests__/
route.test.ts the library decides: the route over the real library and database."""

from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.invoices import collections, collections_availability
from api.invoices.collections_candidates import list_collection_candidates
from api.invoices.collections_rows import insert_row
from api.models.platform import CollectionCase
from api.models.user import User
from api.tests.invoicing.collections_world import ENV_OFF, ENV_ON, CaseWorld, create_case_world
from api.tests.invoicing.conftest import insert_invoice
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> CaseWorld:
  return await create_case_world(session, company, user.id)


async def candidates(world: CaseWorld, **options: Any) -> list[dict[str, Any]]:
  connection = {"minimum_amount": Decimal(0), "reminder_fee_terms_since": None}
  return await list_collection_candidates(world.session, company_id=world.company, connection=connection, features=None, now=world.now, **options)


async def closed_case(world: CaseWorld, **values: Any) -> None:
  await insert_row(
    world.session,
    CollectionCase,
    {
      "company_id": str(world.company),
      "invoice_id": world.invoice,
      "connection_id": (await world.connection())["id"],
      "origin": "handover",
      "start_step": "reminder",
      "submission_status": "registered",
      "provider_case_ref": str(uuid4()),
      "stage": "closed_paid",
      "is_open": False,
      "close_reason": "paid",
      "claim_amount": Decimal(1250),
      "bank_check": {},
      "opened_by": str(world.user),
      "opened_at": "2026-09-01T08:00:00Z",
      "closed_at": "2026-09-01T09:00:00Z",
      "created_at": "2026-09-01T08:00:00Z",
      **values,
    },
  )


class TestListCollectionCandidates:
  async def test_lists_an_overdue_unpaid_invoice_with_no_case_as_a_candidate(self, world: CaseWorld) -> None:
    assert [c["invoice_id"] for c in await candidates(world)] == [world.invoice]

  async def test_leaves_out_an_invoice_whose_latest_case_the_provider_closed_as_paid_until_the_payment_is_booked(self, world: CaseWorld) -> None:
    await closed_case(world)
    assert await candidates(world) == []
    [candidate] = await candidates(world, include_ineligible=True)
    assert "elig_collected_unbooked" in candidate["blocks"]

  async def test_reads_only_the_latest_registered_case(self, world: CaseWorld) -> None:
    """A later withdrawn case lifts the block, and a refused handover is never the provider's answer about payment."""
    await closed_case(world)
    await closed_case(world, stage="closed_other", close_reason="withdrawn", created_at="2026-09-20T08:00:00Z")
    await closed_case(world, submission_status="failed", provider_case_ref=None, created_at="2026-09-25T08:00:00Z")
    [candidate] = await candidates(world, include_ineligible=True)
    assert "elig_collected_unbooked" not in candidate["blocks"]


class TestTheRoute:
  """GET /collections/candidates on the wall clock, with a company that pays for collections."""

  @pytest_asyncio.fixture(autouse=True)
  async def switched_on(self, world: CaseWorld, company: UUID, monkeypatch: pytest.MonkeyPatch) -> Callable[[Any], None]:
    async def paid(*_: Any) -> bool:
      return True

    def switch(env: Any) -> None:
      monkeypatch.setattr(collections, "read_collections_env", lambda: env)

    monkeypatch.setattr(collections_availability.capabilities, "has_capability", paid)
    await world.run("UPDATE collection_connections SET minimum_amount = 100 WHERE company_id = :c", c=company)
    switch({**ENV_ON, "pilot": frozenset({str(company)})})
    return switch

  async def test_answers_503_while_collections_is_dark(self, client: httpx.AsyncClient, switched_on: Callable[[Any], None]) -> None:
    switched_on(ENV_OFF)
    res = await client.get("/collections/candidates")
    assert (res.status_code, res.json()["error"]["code"]) == (503, "COLLECTIONS_DISABLED")

  async def test_lists_the_overdue_invoices_that_can_go_and_with_all_1_the_ones_that_cannot_and_why(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, world: CaseWorld
  ) -> None:
    today = datetime.now(UTC).date()

    async def another(number: str, due: date, total: int) -> str:
      values = {"invoice_date": date(2026, 8, 1), "due_date": due, "total": Decimal(total), "remaining_amount": Decimal(total)}
      return str(await insert_invoice(session, company, user.id, status="sent", invoice_number=number, customer_id=UUID(world.customer), **values))

    await another("20261043", today.replace(year=today.year + 50, day=1), 1250)
    tiny = await another("20261044", date(2026, 8, 31), 50)

    res = await client.get("/collections/candidates")
    assert res.status_code == 200
    [candidate] = res.json()["data"]["candidates"]
    assert (candidate["invoice_id"], candidate["eligible"], candidate["blocks"], candidate["needs_attestation"], candidate["remaining_amount"]) == (
      world.invoice,
      True,
      [],
      False,
      1250,
    )
    listed = (await client.get("/collections/candidates", params={"all": "1"})).json()["data"]["candidates"]
    assert {c["invoice_id"]: c["blocks"] for c in listed} == {world.invoice: [], tiny: ["elig_below_minimum"]}
