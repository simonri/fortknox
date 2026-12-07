"""Port of src/lib/clients/__tests__/fetch-client-overview.test.ts (9 cases; the attest queues' happy path is
needs_stub on purchasing's loadAttestQueues).

The overview runs over database rows here, where the TS queued table answers. A refused read is a statement that
raises (the TS's `{ error }` answer); the team_members role the database cannot hold ('accountant') comes from a fake
session.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.supplier_invoices import service as supplier_invoices
from api.teams import byra
from api.teams.byra import fetch_overview_rows_for_companies, get_byra_membership
from api.tests.banking.conftest import insert_document, insert_inbox_item
from api.tests.banking.match_fakes import insert_supplier_invoice
from api.tests.ledger.conftest import insert_entry, insert_period
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def two_companies(session: AsyncSession, user: User) -> list[dict[str, Any]]:
  alpha = await make_company(session, user, name="Alpha AB", active=False)
  beta = await make_company(session, user, name="Beta AB", active=False)
  await session.execute(text("UPDATE companies SET org_number = '5560125790' WHERE id = :c"), {"c": alpha})
  return [{"id": str(alpha), "name": "Alpha AB", "org_number": "5560125790"}, {"id": str(beta), "name": "Beta AB", "org_number": None}]


async def set_org_number(session: AsyncSession, company_id: str, value: str) -> None:
  await session.execute(
    text("""
      INSERT INTO company_settings (company_id, company_name, org_number) VALUES (:c, 'Beta AB', :o)
      ON CONFLICT (company_id) DO UPDATE SET org_number = EXCLUDED.org_number
    """),
    {"c": company_id, "o": value},
  )


def refuse_sql(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, needle: str, error: Exception) -> None:
  """The statement whose SQL contains `needle` fails with `error`; every other statement runs."""
  execute = session.execute

  async def refusing(statement: Any, *args: Any, **kwargs: Any) -> Any:
    if needle in str(statement):
      raise error
    return await execute(statement, *args, **kwargs)

  monkeypatch.setattr(session, "execute", refusing)


class TestTheByraCustomerNumber:
  async def test_carries_each_clients_number_null_where_none_is_set(self, session: AsyncSession, user: User) -> None:
    companies = await two_companies(session, user)
    await session.execute(text("UPDATE companies SET byra_client_number = 'K-1042' WHERE id = :c"), {"c": companies[0]["id"]})
    rows = await fetch_overview_rows_for_companies(session, companies)
    assert {r["companyId"]: r["clientNumber"] for r in rows} == {companies[0]["id"]: "K-1042", companies[1]["id"]: None}

  async def test_shows_the_org_number_through_the_one_reader_an_empty_company_copy_hides_nothing(self, session: AsyncSession, user: User) -> None:
    companies = await two_companies(session, user)
    beta = companies[1]["id"]
    await set_org_number(session, beta, "556677-8899")
    rows = await fetch_overview_rows_for_companies(session, [{"id": beta, "name": "Beta AB", "org_number": ""}])
    assert rows[0]["orgNumber"] == "556677-8899"
    await set_org_number(session, beta, "")
    other = await fetch_overview_rows_for_companies(session, [{"id": beta, "name": "Beta AB", "org_number": "556677-8899"}])
    assert other[0]["orgNumber"] == "556677-8899"

  async def test_leaves_the_numbers_empty_instead_of_failing_the_overview_when_the_read_fails(
    self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    companies = await two_companies(session, user)
    await session.execute(text("UPDATE companies SET byra_client_number = 'K-1042' WHERE id = :c"), {"c": companies[0]["id"]})
    refuse_sql(session, monkeypatch, "byra_client_number", ProgrammingError("SELECT", {}, Exception("column companies.byra_client_number does not exist")))
    rows = await fetch_overview_rows_for_companies(session, companies)
    assert len(rows) == 2
    assert all(r["clientNumber"] is None for r in rows)


class TestTheInboxCount:
  async def test_counts_the_open_documents_each_once_as_the_worklist_does(self, session: AsyncSession, user: User) -> None:
    companies = await two_companies(session, user)
    alpha, beta = (UUID(c["id"]) for c in companies)
    posted, _ = await insert_entry(session, alpha, user.id, await insert_period(session, alpha, user.id), [("6200", 500, 0), ("1930", 0, 500)])
    reversed_entry, _ = await insert_entry(session, beta, user.id, await insert_period(session, beta, user.id), [("6200", 500, 0), ("1930", 0, 500)])
    await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": reversed_entry})

    d1 = await insert_document(session, alpha, user.id)
    await insert_inbox_item(session, alpha, user.id, document_id=d1)
    await insert_inbox_item(session, alpha, user.id, document_id=d1)
    await insert_inbox_item(session, alpha, user.id, document_id=await insert_document(session, alpha, user.id, journal_entry_id=posted))
    await insert_inbox_item(session, beta, user.id, document_id=await insert_document(session, beta, user.id, journal_entry_id=reversed_entry))
    # Arkiv took it: not open (the TS asserts the routed_to_arkiv_at filter).
    await insert_inbox_item(
      session, beta, user.id, document_id=await insert_document(session, beta, user.id), routed_to_arkiv_at=datetime(2026, 10, 1, 10, tzinfo=UTC)
    )

    rows = await fetch_overview_rows_for_companies(session, companies)

    assert {r["companyId"]: r["inboxCount"] for r in rows} == {str(alpha): 1, str(beta): 1}


class TestTheAttestQueues:
  @pytest.mark.needs_stub("src/lib/supplier-invoices/attest-queues.ts:loadAttestQueues")
  async def test_carries_each_clients_queues_when_asked_null_for_a_client_without_an_attest_step(self, session: AsyncSession, user: User) -> None:
    companies = await two_companies(session, user)
    alpha = companies[0]["id"]
    await session.execute(
      text(
        "INSERT INTO company_attest_policies (company_id, enabled, mode, attesters, preparer_may_attest) VALUES (:c, true, 'any', CAST(:a AS uuid[]), false)"
      ),
      {"c": alpha, "a": [str(user.id)]},
    )
    await session.execute(
      text("""
        INSERT INTO company_settings (company_id, accounting_method) VALUES (:c, 'accrual')
        ON CONFLICT (company_id) DO UPDATE SET accounting_method = 'accrual'
      """),
      {"c": alpha},
    )
    await insert_supplier_invoice(session, UUID(alpha), user.id, status="overdue", due_date=date(2020, 9, 15), total=29625)
    await insert_supplier_invoice(
      session, UUID(alpha), user.id, status="approved", approved_at=datetime(2026, 10, 31, 10, tzinfo=UTC), due_date=date(2999, 11, 19), total=11250
    )
    rows = await fetch_overview_rows_for_companies(session, companies, include_attest=True)
    by_id = {r["companyId"]: r["attest"] for r in rows}
    assert by_id[alpha] == {
      "waiting": {"count": 1, "next_due": "2020-09-15", "overdue": 1},
      "ready": {"count": 1, "next_due": "2999-11-19", "overdue": 0},
    }
    assert by_id[companies[1]["id"]] is None

  async def test_leaves_the_payload_as_it_was_when_not_asked_and_the_columns_empty_when_the_read_fails(
    self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    companies = await two_companies(session, user)
    calls: list[Any] = []

    async def load(*args: Any) -> Any:
      calls.append(args)
      raise RuntimeError("boom")

    monkeypatch.setattr(supplier_invoices, "load_attest_queues", load)
    plain = await fetch_overview_rows_for_companies(session, companies)
    assert all("attest" not in r for r in plain)
    assert calls == []

    failed = await fetch_overview_rows_for_companies(session, companies, include_attest=True)
    assert len(failed) == 2
    assert all("attest" not in r for r in failed)
    assert len(calls) == 1


class FakeSession:
  """A session whose one read answers `row`, or raises `error`."""

  def __init__(self, row: Any = None, error: Exception | None = None) -> None:
    self.row = row
    self.error = error

  @asynccontextmanager
  async def begin_nested(self) -> AsyncIterator[None]:
    yield

  async def execute(self, *_: Any, **__: Any) -> Any:
    if self.error is not None:
      raise self.error
    return SimpleNamespace(one_or_none=lambda: self.row)


class TestGetByraMembership:
  async def test_returns_the_earliest_byra_team_with_a_plain_member_role_for_anything_but_owner_and_admin(self) -> None:
    session = FakeSession(SimpleNamespace(team_id="t-1", role="accountant", name="Siffra"))
    assert await get_byra_membership(session, UUID(int=1)) == byra.ByraMembership(team_id="t-1", team_name="Siffra", role="member")  # type: ignore[arg-type]

  async def test_returns_none_for_a_user_on_no_byra_team(self, session: AsyncSession, user: User) -> None:
    assert await get_byra_membership(session, user.id) is None

  async def test_throws_when_the_read_fails_so_a_byra_member_is_not_taken_for_someone_without_a_byra(self) -> None:
    session = FakeSession(error=OperationalError("SELECT", {}, Exception("connection reset")))
    with pytest.raises(RuntimeError, match="connection reset"):
      await get_byra_membership(session, UUID(int=1))  # type: ignore[arg-type]
