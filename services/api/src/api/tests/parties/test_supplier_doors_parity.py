"""Port of src/app/api/suppliers/__tests__/create-doors.parity.test.ts: one supplier, three doors, one row.

The dashboard's POST /suppliers, the v1 POST and the approval of an agent's staged create_supplier share
api.suppliers.commands.create_supplier: the same input must insert the same row through each. The TS compared the
inserts the table mock saw; here each door runs against real Postgres and must store the same expected row. The v1 door
waits for public_api's route, the approval for agent's commit_pending_operation (needs_stub).
"""

from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.tests.parties.conftest import row
from api.tests.parties.test_article_doors_parity import approve
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# A payee paid by Swedish bank account: the two fields the approval once dropped.
INPUT = {
  "name": "Elnät AB",
  "supplier_type": "swedish_business",
  "org_number": "556677-8899",
  "clearing_number": "8327",
  "account_number": "9123456",
  "bankgiro": "5050-1055",
  "email": "",
}


@pytest.mark.parametrize(
  "door",
  [
    "dashboard",
    pytest.param("v1", marks=pytest.mark.needs_stub("src/app/api/v1/companies/[companyId]/suppliers/route.ts:POST (public_api)")),
    pytest.param("approval", marks=pytest.mark.needs_stub("api.agent.service.commit_pending_operation")),
  ],
)
async def test_inserts_one_row_from_every_door(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, door: str) -> None:
  if door == "dashboard":
    res = await client.post("/suppliers", json=INPUT)
    assert res.status_code == 200, res.text
  elif door == "v1":
    res = await client.post(f"/api/v1/companies/{company}/suppliers", json=INPUT, headers={"Idempotency-Key": "idem1234-aaaa-4abc-8def-1234567890ab"})
    assert res.status_code == 201, res.text
  else:
    committed = await approve(session, company, user, "create_supplier", INPUT)
    assert committed["status"] == "committed", committed

  [supplier] = (await session.execute(text("SELECT id FROM suppliers WHERE company_id = :c"), {"c": company})).scalars()
  stored = await row(session, "suppliers", supplier)
  assert {key: stored[key] for key in (*INPUT, "country", "default_payment_terms", "default_currency", "auto_debit", "default_dimensions", "notes")} == {
    **INPUT,
    "org_number": "5566778899",
    "email": None,
    "country": "SE",
    "default_payment_terms": 30,
    "default_currency": "SEK",
    "auto_debit": False,
    "default_dimensions": {},
    "notes": None,
  }
  assert (stored["user_id"], stored["company_id"]) == (user.id, company)
