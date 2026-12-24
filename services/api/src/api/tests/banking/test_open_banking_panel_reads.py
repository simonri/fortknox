"""The enable-banking settings panel's and account picker's browser reads (api.open_banking.panel_reads), which replace
the supabase-js queries of BankingSettingsPanel and AccountPickerDialog (banking.web.07). Fortknox-only routes with no
Accounted test: these cases pin the PostgREST filters the components sent, against real rows, and the
bank_connections_select scope (`company_id IN user_company_ids()`) they read under."""

from datetime import UTC, date, datetime
from uuid import UUID, uuid4

import httpx
import pytest
from api.models.user import User
from api.tests.banking.conftest import insert_bank_connection, insert_transaction
from api.tests.fixtures.pg import insert_company, insert_user
from api.tests.ledger.conftest import anonymous, insert_entry, insert_period
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def _set(session: AsyncSession, connection_id: UUID, **cols: object) -> None:
  sets = ", ".join(f"{k} = :{k}" for k in cols)
  await session.execute(text(f"UPDATE bank_connections SET {sets} WHERE id = :id"), {"id": connection_id, **cols})


async def _archive(session: AsyncSession, company_id: UUID) -> None:
  await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": company_id})


async def _stranger_company(session: AsyncSession) -> tuple[UUID, UUID]:
  """A company the test user is no member of, with its own owner."""
  stranger = await insert_user(session)
  return await insert_company(session, stranger, name="Främmande AB"), stranger


class TestListBankConnections:
  async def test_lists_every_column_of_the_companys_connections_newest_first(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    older = await insert_bank_connection(session, company, user.id, bank_name="SEB")
    await _set(session, older, created_at=datetime(2026, 1, 1, tzinfo=UTC))
    newer = await insert_bank_connection(session, company, user.id, bank_name="Nordea", status="expired")
    await _set(session, newer, created_at=datetime(2026, 2, 1, tzinfo=UTC))
    other = await make_company(session, user.id, name="Annat AB", active=False)
    await insert_bank_connection(session, other, user.id)

    res = await client.get("/bank-connections")

    assert res.status_code == 200
    data = res.json()["data"]
    assert [r["id"] for r in data] == [str(newer), str(older)]
    assert data[0]["bank_name"] == "Nordea" and data[0]["status"] == "expired"
    # select('*'): the panel reads accounts_data, psu_type, the initial-sync columns and error_message off the row.
    for column in ("accounts_data", "psu_type", "error_message", "initial_sync_requested_from", "superseded_by", "created_at"):
      assert column in data[0]

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "GET", "/bank-connections")).status_code == 401


class TestUserCompanyConnections:
  async def test_reads_live_connections_across_the_callers_companies(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    own = await insert_bank_connection(session, company, user.id, bank_name="SEB")
    await _set(session, own, session_id="s-own")
    sibling = await make_company(session, user.id, name="Syster AB", active=False)
    live = await insert_bank_connection(session, sibling, user.id, bank_name="SEB", status="pending_selection")
    await _set(session, live, session_id="s-sib")
    await insert_bank_connection(session, sibling, user.id, bank_name="SEB", status="revoked")
    await insert_bank_connection(session, sibling, user.id, bank_name="SEB", status="error")
    # An Open Payments connection is no session of this provider: it competes for no login.
    await session.execute(
      text("""INSERT INTO bank_connections (company_id, user_id, provider, bank_name, status, session_id, aggregator, bic)
              VALUES (:c, :u, 'open_payments', 'SEB', 'active', 's-op', 'open_payments', 'ESSESESS')"""),
      {"c": sibling, "u": user.id},
    )

    res = await client.get("/bank-connections/user-companies")

    assert res.status_code == 200
    rows = sorted(res.json()["data"], key=lambda r: r["session_id"])
    assert rows == [
      {"bank_name": "SEB", "company_id": str(company), "session_id": "s-own", "status": "active"},
      {"bank_name": "SEB", "company_id": str(sibling), "session_id": "s-sib", "status": "pending_selection"},
    ]

  async def test_leaves_out_archived_companies_and_companies_the_caller_is_no_member_of(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    archived = await make_company(session, user.id, name="Arkiv AB", active=False)
    await insert_bank_connection(session, archived, user.id)
    await _archive(session, archived)
    stranger_company, stranger = await _stranger_company(session)
    await insert_bank_connection(session, stranger_company, stranger)

    res = await client.get("/bank-connections/user-companies")

    assert res.json() == {"data": []}


class TestBankConnectionCompany:
  async def test_names_the_owning_company_of_a_sibling_companys_connection(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    sibling = await make_company(session, user.id, name="Syster AB", active=False)
    conn = await insert_bank_connection(session, sibling, user.id)

    res = await client.get(f"/bank-connections/{conn}/company")

    assert res.status_code == 200
    assert res.json() == {"company_id": str(sibling)}

  async def test_answers_null_for_a_connection_outside_the_callers_companies(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    stranger_company, stranger = await _stranger_company(session)
    foreign = await insert_bank_connection(session, stranger_company, stranger)
    archived = await make_company(session, user.id, name="Arkiv AB", active=False)
    in_archive = await insert_bank_connection(session, archived, user.id)
    await _archive(session, archived)

    assert (await client.get(f"/bank-connections/{foreign}/company")).json() == {"company_id": None}
    assert (await client.get(f"/bank-connections/{in_archive}/company")).json() == {"company_id": None}
    assert (await client.get(f"/bank-connections/{uuid4()}/company")).json() == {"company_id": None}
    assert (await client.get("/bank-connections/inte-ett-id/company")).json() == {"company_id": None}


class TestBookedCoverage:
  async def test_newest_posted_entry_and_earliest_completed_sie_start(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    period = await insert_period(session, company, user.id)
    lines = [("1930", 0, 800), ("6110", 800, 0)]
    await insert_entry(session, company, user.id, period, lines, entry_date=date(2026, 3, 1), voucher_number=1)
    await insert_entry(session, company, user.id, period, lines, entry_date=date(2026, 4, 15), voucher_number=2)
    await insert_entry(session, company, user.id, period, lines, entry_date=date(2026, 6, 1), status="draft")
    other = await make_company(session, user.id, name="Annat AB", active=False)
    other_period = await insert_period(session, other, user.id)
    await insert_entry(session, other, user.id, other_period, lines, entry_date=date(2026, 9, 1), voucher_number=1)
    for status, start in (("completed", date(2025, 1, 1)), ("completed", date(2024, 1, 1)), ("failed", date(2023, 1, 1))):
      await session.execute(
        text("""INSERT INTO sie_imports (company_id, user_id, filename, file_hash, sie_type, status, fiscal_year_start)
                VALUES (:c, :u, 'x.se', md5(gen_random_uuid()::text), 4, :s, :f)"""),
        {"c": company, "u": user.id, "s": status, "f": start},
      )
    await session.execute(
      text("""INSERT INTO sie_imports (company_id, user_id, filename, file_hash, sie_type, status)
              VALUES (:c, :u, 'y.se', md5(gen_random_uuid()::text), 4, 'completed')"""),
      {"c": company, "u": user.id},
    )

    res = await client.get("/bank-connections/booked-coverage")

    assert res.status_code == 200
    assert res.json() == {"last_booked_date": "2026-04-15", "sie_coverage_start": "2024-01-01"}

  @pytest.mark.parametrize(("job_state", "job_kind"), [("undoing", "import"), ("completed", "duplicate_repair")])
  async def test_a_sie_import_that_is_not_in_place_covers_nothing(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, job_state: str, job_kind: str
  ) -> None:
    await session.execute(
      text("""INSERT INTO sie_imports (company_id, user_id, filename, file_hash, sie_type, status, fiscal_year_start, job_state, job_kind, job_phase)
              VALUES (:c, :u, 'x.se', md5(gen_random_uuid()::text), 4, 'completed', '2024-01-01', :s, :k, :p)"""),
      {"c": company, "u": user.id, "s": job_state, "k": job_kind, "p": "undo" if job_state == "undoing" else "finalize"},
    )
    assert (await client.get("/bank-connections/booked-coverage")).json()["sie_coverage_start"] is None

  async def test_nulls_on_empty_books(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.get("/bank-connections/booked-coverage")).json() == {"last_booked_date": None, "sie_coverage_start": None}


class TestLatestImport:
  async def test_newest_date_over_the_connection_and_the_rows_it_superseded(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    conn = await insert_bank_connection(session, company, user.id, status="pending_selection")
    old = await insert_bank_connection(session, company, user.id, status="revoked")
    await _set(session, old, superseded_by=conn)
    unrelated = await insert_bank_connection(session, company, user.id)
    await insert_transaction(session, company, user.id, tx_date=date(2026, 3, 1), bank_connection_id=conn)
    await insert_transaction(session, company, user.id, tx_date=date(2026, 5, 2), bank_connection_id=old)
    await insert_transaction(session, company, user.id, tx_date=date(2026, 8, 1), bank_connection_id=unrelated)

    res = await client.get(f"/bank-connections/{conn}/latest-import")

    assert res.status_code == 200
    assert res.json() == {"date": "2026-05-02"}

  async def test_null_on_a_first_connect(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    conn = await insert_bank_connection(session, company, user.id, status="pending_selection")
    assert (await client.get(f"/bank-connections/{conn}/latest-import")).json() == {"date": None}

  async def test_another_companys_rows_never_count(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    other = await make_company(session, user.id, name="Annat AB", active=False)
    conn = await insert_bank_connection(session, other, user.id)
    await insert_transaction(session, other, user.id, tx_date=date(2026, 5, 2), bank_connection_id=conn)
    assert (await client.get(f"/bank-connections/{conn}/latest-import")).json() == {"date": None}

  async def test_an_unreadable_id_is_an_error_not_a_first_connect(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.get("/bank-connections/inte-ett-id/latest-import")).status_code == 500
