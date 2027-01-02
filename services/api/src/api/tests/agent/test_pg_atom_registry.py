"""Port of tests/pg/agent-atom-registry.pg.test.ts (6): what the seed revisions leave in agent_atom_registry, who reads and
writes it, and that an incremental seed ends where a full one would.

The catalogue has no row-level rule here: a signed-in user reads it through GET /agent/skills, and only the community
review (the platform's own publishing) and the seed write it."""

import re
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from api.cli.agent import REPO_ROOT
from api.cli.agent.atom_discovery import DiscoveredAtom, discover_atoms
from api.cli.agent.skill_bodies import build_migration_sql, load_manifest, plan_seed
from api.models.sql import read_statements
from api.reconciliation import db
from api.tests.fixtures.pg import Seeded
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SOURCE = Path(__file__).resolve().parents[2]
VAT = "horizontal/swedish-vat"
VAT_REFERENCE = f"{VAT}/vat-compliance-reference"


class TestTheSeededCatalogue:
  async def test_holds_active_atoms_with_a_body_and_no_swarm_ids(self, session: AsyncSession) -> None:
    rows = await db.rows(session, "SELECT id, body, mcp_exposed FROM agent_atom_registry WHERE is_active")
    assert rows
    # The only read path is this body: nothing falls back to the files.
    assert [row["id"] for row in rows if not row["body"] or row["mcp_exposed"] is not True] == []
    ids = {row["id"] for row in rows}
    assert [id_ for id_ in ids if "swarm" in id_] == []
    assert VAT in ids

  async def test_links_every_reference_child_to_a_top_level_skill(self, session: AsyncSession) -> None:
    children = await db.rows(
      session,
      """
      SELECT c.id, c.body, c.parent_atom_id, p.id AS parent, p.parent_atom_id AS grandparent
        FROM agent_atom_registry c LEFT JOIN agent_atom_registry p ON p.id = c.parent_atom_id
       WHERE c.parent_atom_id IS NOT NULL
      """,
    )
    assert children
    assert [child["id"] for child in children if child["parent"] is None or child["grandparent"] is not None] == []
    [vat] = [child for child in children if child["id"] == VAT_REFERENCE]
    assert vat["parent_atom_id"] == VAT
    assert vat["body"]

  async def test_the_catalogue_hides_references_and_their_parent_names_them(self, client: httpx.AsyncClient, tenant: Seeded) -> None:
    listed = [skill["id"] for skill in (await client.get("/agent/skills")).json()["data"]]
    assert [id_ for id_ in listed if id_.count("/") == 2] == []
    assert VAT in listed
    body = (await client.get("/agent/skills", params={"slug": VAT})).json()["data"]["body"]
    assert f'gnubok_load_skill("{VAT_REFERENCE}")' in body

  async def test_a_signed_in_user_reads_the_catalogue_but_has_no_way_to_write_it(self, client: httpx.AsyncClient, tenant: Seeded) -> None:
    assert (await client.get("/agent/skills")).json()["data"]
    atom = {"id": "horizontal/hacker", "tier": "horizontal", "title": "x", "description": "x", "body_path": "x"}
    assert (await client.post("/agent/skills", json=atom)).status_code == 405
    write = re.compile(r"(INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+(public\.)?agent_atom_registry\b|\bAgentAtomRegistry\(", re.IGNORECASE)
    writers = {path.relative_to(SOURCE).as_posix() for path in SOURCE.rglob("*.py") if write.search(path.read_text(encoding="utf-8"))}
    assert {path for path in writers if not path.startswith(("tests/", "models/"))} == {
      "agent/skills/community_review.py",
      "agent/skills/community_sync.py",
      "cli/agent/skill_bodies.py",
      "cli/agent/skills_admin.py",
    }


def seed_atom(id_: str, **overrides: Any) -> DiscoveredAtom:
  values: dict[str, Any] = {
    "id": id_,
    "tier": id_.split("/")[0],
    "slug": "zz-seed",
    "title": "Seed test",
    "description": "desc",
    "estimated_tokens": 1,
    "body_path": ".claude/skills/zz-seed/SKILL.md",
    "body": "body",
  }
  return DiscoveredAtom(**{**values, **overrides})


class TestIncrementalSeeds:
  async def test_every_revision_replayed_leaves_each_atom_as_its_files_and_the_manifest_say(self, session: AsyncSession) -> None:
    discovered = discover_atoms(REPO_ROOT)
    manifest = load_manifest(REPO_ROOT)
    stored = {
      row["id"]: row
      for row in await db.rows(
        session,
        """
        SELECT id, tier, title, description, sni_prefixes, trigger_signals, estimated_tokens, body_path, body, parent_atom_id,
               version, schema_version, is_active, mcp_exposed
          FROM agent_atom_registry
        """,
      )
    }
    # A seed carries only what changed, so a manifest committed without its revision leaves a stale row: it shows here.
    drift: list[str] = []
    for atom in discovered:
      row = stored.get(atom.id)
      if atom.audience == "developer":
        if row and (row["is_active"] or row["mcp_exposed"]):
          drift.append(f"{atom.id}: developer-only yet active")
      elif row is None:
        drift.append(f"{atom.id}: no row")
      else:
        columns = [c for c in row if c not in ("version", "is_active", "mcp_exposed")]
        expected = {**{c: getattr(atom, c) for c in columns}, "version": manifest[atom.id]["version"]}
        drift += [f"{atom.id}: {column}" for column, value in expected.items() if row[column] != value]
    assert drift == []

  async def test_an_incremental_seed_leaves_the_registry_as_a_full_seed_would(self, session: AsyncSession, tmp_path: Path) -> None:
    parent = seed_atom("vertical/zz-seed-parent", body="parent v1")
    ref = seed_atom("vertical/zz-seed-parent/ref", parent_atom_id=parent.id, title="Ref v1")
    wire = seed_atom("vertical/zz-seed-parent/wire", parent_atom_id=parent.id)
    kept = seed_atom("modifier/zz-seed-kept", sni_prefixes=["62"], trigger_signals={"b": 1, "a": [2]})
    deleted = seed_atom("modifier/zz-seed-deleted")
    community = seed_atom("community/zz-seed-gone", mcp_exposed=True, reviewed_at="2026-09-17")
    # Since then: the parent's body edited, ref retitled, wire marked developer-only, the community skill and one modifier
    # deleted, one atom added.
    after = [kept, seed_atom("modifier/zz-seed-new"), replace(parent, body="parent v2"), replace(ref, title="Ref v2")]
    developer_only = [wire.id]

    first = plan_seed([community, kept, deleted, parent, ref, wire], [], {})
    plan = plan_seed(after, developer_only, first.manifest)
    assert kept.id not in [atom.id for atom in plan.upserts]
    incremental = build_migration_sql(plan.upserts, plan.versions, plan.withdrawn)
    # Every atom, every developer-only id and the removed community skills.
    removed_community = [id_ for id_ in plan.removed if id_.startswith("community/")]
    full = build_migration_sql(after, plan.versions, [*removed_community, *developer_only])

    async def seed(sql: str) -> None:
      # Statement by statement, as the revision runs it.
      file = tmp_path / "seed.sql"
      file.write_text(sql)
      for _, _, statement in read_statements(file):
        await (await session.connection()).exec_driver_sql(statement)

    async def seeded_by(sql: str) -> list[dict[str, Any]]:
      savepoint = await session.begin_nested()
      await seed(sql)
      rows = await db.rows(
        session, "SELECT to_jsonb(r) - 'created_at' - 'updated_at' AS row FROM agent_atom_registry r WHERE r.id LIKE '%/zz-seed-%' ORDER BY r.id"
      )
      await savepoint.rollback()
      return [row["row"] for row in rows]

    await seed(build_migration_sql(first.upserts, first.versions, first.withdrawn))
    via_incremental = await seeded_by(incremental)
    assert via_incremental == await seeded_by(full)

    rows = {row["id"]: row for row in via_incremental}
    assert len(rows) == 7
    assert (rows[parent.id]["body"], rows[parent.id]["version"]) == ("parent v2", 2)
    assert (rows[ref.id]["title"], rows[ref.id]["version"]) == ("Ref v2", 2)
    assert [(rows[id_]["version"], rows[id_]["is_active"]) for id_ in (kept.id, "modifier/zz-seed-new")] == [(1, True)] * 2
    assert [(rows[id_]["is_active"], rows[id_]["mcp_exposed"]) for id_ in (wire.id, community.id)] == [(False, False)] * 2
    assert rows[deleted.id]["is_active"] is True
