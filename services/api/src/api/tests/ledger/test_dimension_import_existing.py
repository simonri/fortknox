"""Port of src/app/api/dimensions/__tests__/import-existing.test.ts (7): POST /dimensions/import-existing.

The scan runs against the migrated database: the TS's queued line pages are posted lines carrying the codes. Two
cases needed the database to misbehave the way the TS's queue did: legacy codes the jel_dimensions_well_formed CHECK
now refuses (the CHECK is NOT VALID, so such rows exist in old books; the test drops it inside its own transaction),
and an insert the upsert skips (a BEFORE INSERT trigger that drops the row, as a raced duplicate is dropped).
"""

from uuid import UUID

import httpx
import pytest
from api.dimensions.ensure import ensure_company_dimensions
from api.events.bus import event_bus
from api.events.types import CoreEvent
from api.models.user import User
from api.tests.ledger.conftest import anonymous, insert_dimension_value, insert_entry, insert_period
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def registry(session: AsyncSession, company: UUID) -> dict[int, dict[str, bool]]:
  rows = await session.execute(
    text("""
      SELECT d.sie_dim_no, v.code, v.is_active, v.name FROM dimensions d
      LEFT JOIN dimension_values v ON v.dimension_id = d.id
      WHERE d.company_id = :c ORDER BY d.sie_dim_no, v.code
    """),
    {"c": company},
  )
  out: dict[int, dict[str, bool]] = {}
  for row in rows:
    out.setdefault(row.sie_dim_no, {})
    if row.code is not None:
      out[row.sie_dim_no][row.code] = row.is_active
  return out


async def tag_lines(session: AsyncSession, company: UUID, user: User, bags: list[dict[str, str]]) -> None:
  period = await insert_period(session, company, user.id)
  for bag in bags:
    await insert_entry(session, company, user.id, period, [("5010", 100, 0, bag), ("1930", 0, 100)])


async def system_dimension(session: AsyncSession, company: UUID, sie_dim_no: int) -> UUID:
  await ensure_company_dimensions(session, company)
  return (await session.execute(text("SELECT id FROM dimensions WHERE company_id = :c AND sie_dim_no = :n"), {"c": company, "n": sie_dim_no})).scalar_one()


class TestImportExisting:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", "/dimensions/import-existing")).status_code == 401

  async def test_returns_created_0_when_no_line_carries_dimensions(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await tag_lines(session, company, user, [{}])
    res = await client.post("/dimensions/import-existing")
    assert res.status_code == 200
    assert res.json() == {"created": 0}

  async def test_creates_inactive_placeholder_values_for_codes_missing_from_the_registry(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    created: list[CoreEvent] = []

    async def emit(ev: CoreEvent, *, session: AsyncSession | None) -> None:
      created.append(ev)

    monkeypatch.setattr(event_bus, "emit", emit)
    # KS01 (dim 1) twice, P001 (dim 6) once, BUTIK already registered.
    kst = await system_dimension(session, company, 1)
    await insert_dimension_value(session, company, kst, "BUTIK")
    await tag_lines(session, company, user, [{"1": "KS01"}, {"1": "KS01", "6": "P001"}, {"1": "BUTIK"}])

    res = await client.post("/dimensions/import-existing")
    assert res.status_code == 200
    assert res.json()["created"] == 2
    reg = await registry(session, company)
    assert reg[1] == {"BUTIK": True, "KS01": False}
    assert reg[6] == {"P001": False}
    # Each registered code is announced, archived, with its dimension.
    assert [e.type for e in created] == ["dimension_value.created", "dimension_value.created"]
    announced = sorted(
      (e.payload.dimension_value.sie_dim_no, e.payload.dimension_value.dimension_name, e.payload.dimension_value.code, e.payload.dimension_value.is_active)
      for e in created
    )
    assert announced == [(1, "Kostnadsställe", "KS01", False), (6, "Projekt", "P001", False)]
    assert (created[0].payload.company_id, created[0].payload.user_id) == (str(company), str(user.id))

  async def test_sanitizes_candidate_codes_like_the_pr1_backfill_and_de_duplicates_after_sanitization(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await session.execute(text("ALTER TABLE journal_entry_lines DROP CONSTRAINT jel_dimensions_well_formed"))
    # 'KS"01"' and 'KS{01}' both sanitize to KS01 (one candidate); a 50-char code is capped at 40; '"{}"' sanitizes
    # to empty and is dropped.
    await tag_lines(session, company, user, [{"1": 'KS"01"'}, {"1": "KS{01}"}, {"1": "X" * 50}, {"1": '"{}"'}])

    res = await client.post("/dimensions/import-existing")
    assert res.status_code == 200
    assert res.json()["created"] == 2
    assert set((await registry(session, company))[1]) == {"KS01", "X" * 40}

  async def test_tolerates_duplicates_in_the_batch_created_counts_only_the_rows_inserted(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await tag_lines(session, company, user, [{"1": "KS01"}, {"1": "KS02"}])
    # A raced KS02 the snapshot missed: the insert skips it instead of aborting the batch.
    await session.execute(
      text("""
        CREATE OR REPLACE FUNCTION pg_temp.skip_ks02() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN IF NEW.code = 'KS02' THEN RETURN NULL; END IF; RETURN NEW; END $$
      """)
    )
    await session.execute(text("CREATE TRIGGER skip_ks02 BEFORE INSERT ON dimension_values FOR EACH ROW EXECUTE FUNCTION pg_temp.skip_ks02()"))

    res = await client.post("/dimensions/import-existing")
    assert res.status_code == 200
    assert res.json()["created"] == 1

  async def test_creates_a_registry_dimension_for_an_unregistered_dim_number_found_on_lines(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await tag_lines(session, company, user, [{"7": "AVD-A"}])
    res = await client.post("/dimensions/import-existing")
    assert res.status_code == 200
    assert res.json()["created"] == 1
    dim7 = (await session.execute(text("SELECT name, is_system FROM dimensions WHERE company_id = :c AND sie_dim_no = 7"), {"c": company})).mappings().one()
    assert dict(dim7) == {"name": "Dimension 7", "is_system": False}
    assert (await registry(session, company))[7] == {"AVD-A": False}

  async def test_returns_500_dimension_import_failed_when_the_scan_blows_up(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await tag_lines(session, company, user, [{"7": "AVD-A"}])
    await session.execute(
      text("""
        CREATE OR REPLACE FUNCTION pg_temp.boom7() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN IF NEW.sie_dim_no = 7 THEN RAISE EXCEPTION 'relation missing'; END IF; RETURN NEW; END $$
      """)
    )
    await session.execute(text("CREATE TRIGGER boom7 BEFORE INSERT ON dimensions FOR EACH ROW EXECUTE FUNCTION pg_temp.boom7()"))
    res = await client.post("/dimensions/import-existing")
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "DIMENSION_IMPORT_FAILED"
