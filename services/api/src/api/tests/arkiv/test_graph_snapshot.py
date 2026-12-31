"""Ports of src/lib/arkiv/graph/__tests__/snapshot.test.ts and snapshot-many-companies.test.ts: real snapshot rows, a
counting builder."""

from typing import Any
from uuid import UUID

import pytest
from api.arkiv.graph import snapshot
from api.arkiv.graph.build import GRAPH_VERSION
from api.arkiv.graph.snapshot import get_company_graph, mark_company_graph_stale, refresh_company_graph, refresh_stale_graphs
from api.tests.arkiv.conftest import break_table
from api.tests.documents.conftest import row, rows
from api.tests.fixtures.pg import Seeded, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

BUILT = {"version": GRAPH_VERSION, "computed_at": "2026-10-01T10:00:00Z", "nodes": [{"ref": "a"}], "links": []}


class Builder:
  def __init__(self) -> None:
    self.built: list[str] = []
    self.failing: str | None = None

  async def __call__(self, session: AsyncSession, company_id: UUID | str, _today: str) -> dict[str, Any]:
    self.built.append(str(company_id))
    await session.execute(text("SELECT 1/0" if str(company_id) == self.failing else "SELECT 1"))
    return BUILT


@pytest.fixture
def builder(monkeypatch: pytest.MonkeyPatch) -> Builder:
  builder = Builder()
  monkeypatch.setattr(snapshot, "build_company_graph", builder)
  return builder


async def store(session: AsyncSession, company_id: UUID | str, *, age: str = "0", version: int = GRAPH_VERSION, stale: bool = False) -> None:
  await session.execute(
    text("""
      INSERT INTO arkiv_graph_snapshots (company_id, graph, computed_at, stale)
      VALUES (:c, jsonb_build_object('version', CAST(:v AS int), 'nodes', '[]'::jsonb), now() - CAST(CAST(:age AS text) AS interval), :stale)
      ON CONFLICT (company_id) DO UPDATE SET graph = EXCLUDED.graph, computed_at = EXCLUDED.computed_at, stale = EXCLUDED.stale
    """),
    {"c": str(company_id), "v": version, "age": age, "stale": stale},
  )


class TestCompanyGraphSnapshot:
  async def test_serves_a_fresh_snapshot_without_building(self, session: AsyncSession, tenant: Seeded, builder: Builder) -> None:
    await store(session, tenant.company_id)
    assert (await get_company_graph(session, tenant.company_id))["nodes"] == []
    assert builder.built == []

  async def test_rebuilds_and_saves_when_the_snapshot_is_missing_stale_or_old(self, session: AsyncSession, tenant: Seeded, builder: Builder) -> None:
    assert await get_company_graph(session, tenant.company_id) == BUILT
    saved = await row(session, "SELECT node_count, stale FROM arkiv_graph_snapshots WHERE company_id = :c", c=tenant.company_id)
    assert saved == {"node_count": 1, "stale": False}
    await store(session, tenant.company_id, stale=True)
    await get_company_graph(session, tenant.company_id)
    await store(session, tenant.company_id, age="25 hours")
    await get_company_graph(session, tenant.company_id)
    assert len(builder.built) == 3

  async def test_rebuilds_a_snapshot_an_older_builder_drew_however_fresh(self, session: AsyncSession, tenant: Seeded, builder: Builder) -> None:
    await store(session, tenant.company_id, version=GRAPH_VERSION - 1)
    assert await get_company_graph(session, tenant.company_id) == BUILT
    assert len(builder.built) == 1

  async def test_keeps_the_graph_when_the_save_fails_and_marks_stale_without_ever_raising(
    self, session: AsyncSession, tenant: Seeded, builder: Builder
  ) -> None:
    await break_table(session, "arkiv_graph_snapshots")
    assert await refresh_company_graph(session, tenant.company_id, "2026-10-01") == BUILT
    await mark_company_graph_stale(session, tenant.company_id)


class TestRefreshStaleGraphs:
  async def test_rebuilds_the_missing_snapshots_and_then_the_oldest_within_the_budget(self, session: AsyncSession, builder: Builder) -> None:
    fresh, old, older, stale, missing, unreached = [str((await seed_company(session)).company_id) for _ in range(6)]
    await store(session, fresh, age="1 hour")
    await store(session, old, age="26 hours")
    await store(session, older, age="30 hours")
    await store(session, stale, age="2 hours", stale=True)
    await store(session, unreached, age="1 hour", stale=True)
    builder.failing = older
    out = await refresh_stale_graphs(session, [fresh, old, older, stale, missing, unreached], 4, "2026-10-01")
    assert out == {"refreshed": 3, "failed": 1}
    assert builder.built == [missing, older, old, stale]
    drawn = {str(r["company_id"]) for r in await rows(session, "SELECT company_id FROM arkiv_graph_snapshots WHERE node_count = 1")}
    assert drawn == {missing, old, stale}

  async def test_takes_every_company_of_a_large_rollout(self, session: AsyncSession, builder: Builder) -> None:
    """Accounted read the snapshots in slices of 100 ids for its gateway; one read takes 500 here."""
    user_id = (await seed_company(session)).user_id
    await session.execute(
      text("""
        INSERT INTO companies (id, name, entity_type, created_by)
        SELECT CAST('cccccccc-0000-4000-8000-' || lpad(n::text, 12, '0') AS uuid), 'Bolag ' || n, 'aktiebolag', :u FROM generate_series(1, 500) n
      """),
      {"u": user_id},
    )
    # Every tenth of the even ones has none, the odd ones a fresh one, the others one more than a day old, the higher the older.
    await session.execute(
      text("""
        INSERT INTO arkiv_graph_snapshots (company_id, graph, computed_at)
        SELECT CAST('cccccccc-0000-4000-8000-' || lpad(n::text, 12, '0') AS uuid), '{}',
               now() - CASE WHEN n % 2 = 1 THEN interval '1 hour' ELSE interval '25 hours' + n * interval '1 minute' END
        FROM generate_series(1, 500) n WHERE n % 50 <> 0
      """)
    )
    ids = [f"cccccccc-0000-4000-8000-{n:012d}" for n in range(1, 501)]
    assert await refresh_stale_graphs(session, ids, 100, "2026-10-01") == {"refreshed": 100, "failed": 0}
    missing = ids[49::50]
    oldest_first = [ids[n - 1] for n in range(500, 0, -2) if n % 50]
    assert builder.built == [*missing, *oldest_first][:100]
    assert await scalar(session, "SELECT count(*) FROM arkiv_graph_snapshots WHERE node_count = 1") == 100

  async def test_no_company_is_no_read_and_a_read_that_fails_raises(self, session: AsyncSession, tenant: Seeded, builder: Builder) -> None:
    await break_table(session, "arkiv_graph_snapshots")
    assert await refresh_stale_graphs(session, [], 100) == {"refreshed": 0, "failed": 0}
    with pytest.raises(Exception, match="graph snapshot list failed"):
      await refresh_stale_graphs(session, [str(tenant.company_id)], 100)
    assert builder.built == []
