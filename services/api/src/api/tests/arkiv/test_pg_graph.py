"""Port of tests/pg/arkiv-graph.pg.test.ts (arkiv phase 9b): one graph snapshot per company, refreshed in place.

Accounted closed the table to browser roles by grants, because only its service rebuilt a stale or missing snapshot. Fortknox has
no browser roles (PLAN 4.1 step 4): get_company_graph is the only reader and rebuilds on the way out
(tests/arkiv/test_graph_snapshot.py), and the company scope keeps another company's row from an ORM read.
"""

from typing import Any
from uuid import UUID

import pytest
from api.arkiv.repository import mark_graph_stale, save_graph_snapshot
from api.companies.scoping import company_scope
from api.models.arkiv import ArkivGraphSnapshot
from api.tests.documents.conftest import rows
from api.tests.fixtures.pg import insert_user, refused, seed_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.mark.asyncio
class TestArkivGraphSnapshots:
  async def test_holds_one_row_per_company_refreshed_in_place_and_hidden_from_strangers(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    stranger = await insert_user(session)

    async def save(nodes: list[Any]) -> None:
      saved = await save_graph_snapshot(session, s.company_id, {"nodes": nodes, "links": [], "computed_at": "2026-09-17T10:00:00Z"})
      assert saved.error is None

    async def read(user_id: UUID) -> list[int]:
      async with company_scope(session, user_id, s.company_id):
        return list(await session.scalars(select(ArkivGraphSnapshot.node_count).where(ArkivGraphSnapshot.company_id == s.company_id)))

    await save([])
    async with refused(session, "arkiv_graph_snapshots_pkey"):
      await session.execute(text("INSERT INTO arkiv_graph_snapshots (company_id, graph) VALUES (:c, '{}')"), {"c": s.company_id})
    assert await read(s.user_id) == [0]
    assert await read(stranger) == []

    # The service upserts in place: one row per company, refreshed rather than duplicated.
    await mark_graph_stale(session, s.company_id)
    await save([1])
    after = await rows(session, "SELECT node_count, stale FROM arkiv_graph_snapshots WHERE company_id = :c", c=s.company_id)
    assert after == [{"node_count": 1, "stale": False}]
