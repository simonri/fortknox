"""GET /bookkeeping/booking-screen: the reads of Accounted's /bokfor server page (src/app/(dashboard)/bokfor/page.tsx),
which had no test of its own beyond the web's key pin. The found document's rule is inbox_available's, tested there."""

from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.bookkeeping.conftest import anonymous, error_code, insert_period
from api.tests.documents.conftest import insert_doc, seed
from api.tests.documents.test_inbox_available import item
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry, insert_transaction
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PATH = "/bookkeeping/booking-screen"


@pytest_asyncio.fixture
async def tenant(session: AsyncSession, company: UUID, user: User) -> Seeded:
  period = await insert_period(session, company, user.id, "2026-01-01", "2026-12-31")
  return Seeded(user_id=user.id, company_id=company, fiscal_period_id=period)


async def test_401_when_not_authenticated(app: FastAPI) -> None:
  assert (await anonymous(app, "GET", f"{PATH}?transaktion={uuid4()}")).status_code == 401


async def test_404_without_a_row_of_the_company(client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
  other = await seed(session, name="Annat AB")
  foreign = await insert_transaction(session, other.company_id, other.user_id)
  for query in ("", "?transaktion=not-a-uuid", f"?transaktion={uuid4()}", f"?transaktion={foreign}"):
    res = await client.get(f"{PATH}{query}")
    assert (res.status_code, error_code(res)) == (404, "NOT_FOUND")


async def test_answers_the_row_and_the_free_document_found_for_it(client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
  tx = await insert_transaction(session, tenant.company_id, tenant.user_id)
  inbox_item = await item(session, tenant, await insert_doc(session, tenant, file_name="kvitto.jpg"))
  data = (await client.get(f"{PATH}?transaktion={tx}&underlag={inbox_item}")).json()["data"]
  assert (data["transaction"]["id"], data["transaction"]["company_id"]) == (str(tx), str(tenant.company_id))
  assert (data["found"]["inbox_item_id"], data["found"]["file_name"], data["found_failed"]) == (str(inbox_item), "kvitto.jpg", False)
  plain = (await client.get(f"{PATH}?transaktion={tx}")).json()["data"]
  assert (plain["found"], plain["found_failed"]) == (None, False)


async def test_holds_nothing_taken_meanwhile_and_says_a_failed_read(client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
  tx = await insert_transaction(session, tenant.company_id, tenant.user_id)
  taken = await item(session, tenant, await insert_doc(session, tenant), matched_transaction_id=tx)
  data = (await client.get(f"{PATH}?transaktion={tx}&underlag={taken}")).json()["data"]
  assert (data["found"], data["found_failed"]) == (None, False)
  failed = (await client.get(f"{PATH}?transaktion={tx}&underlag=not-a-uuid")).json()["data"]
  assert (failed["transaction"]["id"], failed["found"], failed["found_failed"]) == (str(tx), None, True)


@pytest.mark.parametrize("holder", ["document", "verifikat"])
async def test_holds_nothing_for_a_row_with_its_own_underlag_or_verifikat(
  client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, holder: str
) -> None:
  tx = await insert_transaction(session, tenant.company_id, tenant.user_id)
  inbox_item = await item(session, tenant, await insert_doc(session, tenant))
  if holder == "document":
    own = await insert_doc(session, tenant, file_name="eget.pdf")
    await session.execute(text("UPDATE transactions SET document_id = :d WHERE id = :t"), {"d": own, "t": tx})
  else:
    entry = await insert_posted_journal_entry(session, tenant, voucher_number=1, lines=[Line("6110", debit_amount=100), Line("1930", credit_amount=100)])
    await session.execute(text("UPDATE transactions SET journal_entry_id = :e WHERE id = :t"), {"e": entry, "t": tx})
  data = (await client.get(f"{PATH}?transaktion={tx}&underlag={inbox_item}")).json()["data"]
  assert (data["found"], data["found_failed"]) == (None, False)
