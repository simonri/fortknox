"""Port of scripts/__tests__/generate-skill-bodies.test.ts, plus the command on a repository of its own and what the seed
revisions leave in the database."""

import hashlib
import json
import re
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from api.cli.agent import REPO_ROOT
from api.cli.agent.atom_discovery import DiscoveredAtom, discover_atoms
from api.cli.agent.skill_bodies import Manifest, atom_hash, build_migration_sql, generate, load_manifest, plan_seed
from api.models.sql import read_statements
from api.reconciliation import db
from sqlalchemy.ext.asyncio import AsyncSession


def atom(**overrides: Any) -> DiscoveredAtom:
  values: dict[str, Any] = {
    "id": "horizontal/test",
    "tier": "horizontal",
    "slug": "test",
    "title": "Test",
    "description": "desc",
    "estimated_tokens": 1,
    "body_path": ".claude/skills/test/SKILL.md",
    "body": "body",
  }
  return DiscoveredAtom(**{**values, **overrides})


ONE = {"horizontal/test": 1}


class TestBuildMigrationSql:
  def test_dollar_quotes_bodies_with_backticks_dollars_quotes_and_the_default_tag(self) -> None:
    tricky = "Body with `code`, $$dollars$$, 'single' and \"double\" quotes, and a $gb$ tag."
    sql = build_migration_sql([atom(body=tricky, description=tricky)], ONE)
    assert tricky in sql
    assert "$gb0$" in sql
    assert "ON CONFLICT (id) DO UPDATE" in sql

  def test_emits_a_text_array_for_sni_prefixes_and_jsonb_for_trigger_signals(self) -> None:
    sql = build_migration_sql([atom(sni_prefixes=["62.01", "62.02"], trigger_signals={"foo": "bar"})], ONE)
    assert "ARRAY['62.01', '62.02']::text[]" in sql
    assert '$gb${"foo":"bar"}$gb$::jsonb' in sql

  def test_escapes_single_quotes_in_short_text_fields(self) -> None:
    assert "'O''Brien & Co'" in build_migration_sql([atom(title="O'Brien & Co")], ONE)

  def test_emits_null_for_top_level_skills_and_a_quoted_id_for_reference_children(self) -> None:
    child = "horizontal/swedish-vat/vat-compliance-reference"
    pair = [atom(id="horizontal/swedish-vat"), atom(id=child, parent_atom_id="horizontal/swedish-vat")]
    sql = build_migration_sql(pair, {a.id: 1 for a in pair})
    assert ", body, parent_atom_id, version," in sql
    assert "parent_atom_id = EXCLUDED.parent_atom_id" in sql
    assert "$gb$body$gb$,\n    NULL," in sql
    assert "'horizontal/swedish-vat',\n    1," in sql

  def test_preserves_the_kill_switch_and_non_community_curation_on_a_re_seed(self) -> None:
    sql = build_migration_sql([atom()], ONE)
    columns = re.search(r"INSERT INTO public\.agent_atom_registry\s*\n\s*\(([^)]*)\)", sql)
    assert columns
    assert "mcp_exposed" in columns[1]
    assert "is_active" not in columns[1]
    update = sql[sql.index("DO UPDATE SET") :]
    assert "CASE WHEN EXCLUDED.tier = 'community' THEN EXCLUDED.mcp_exposed ELSE public.agent_atom_registry.mcp_exposed END" in update
    assert "is_active" not in update

  def test_switches_withdrawn_rows_off_by_id_never_deleting_them(self) -> None:
    sql = build_migration_sql([atom()], ONE, ["community/withdrawn", "horizontal/test/wire-format"])
    assert "SET is_active = false, mcp_exposed = false WHERE id IN ('community/withdrawn', 'horizontal/test/wire-format')" in sql
    assert "DELETE FROM" not in sql
    assert "horizontal/test/wire-format" not in sql[: sql.index("ON CONFLICT")]

  def test_emits_no_insert_when_a_seed_only_withdraws(self) -> None:
    sql = build_migration_sql([], {}, ["community/withdrawn"])
    assert "INSERT INTO" not in sql
    assert "WHERE id IN ('community/withdrawn')" in sql


class TestAtomHash:
  @pytest.mark.parametrize(
    "edit",
    [
      {"tier": "vertical"},
      {"title": "Other title"},
      {"description": "other desc"},
      {"sni_prefixes": ["63"]},
      {"trigger_signals": {"a": 2}},
      {"estimated_tokens": 2},
      {"body_path": ".claude/skills/other/SKILL.md"},
      {"body": "other body"},
      {"parent_atom_id": "horizontal/parent"},
      {"schema_version": 2},
      {"mcp_exposed": False},
      {"reviewed_at": "2026-10-01"},
    ],
    ids=lambda edit: next(iter(edit)),
  )
  def test_changes_with_every_column_the_seed_writes(self, edit: dict[str, Any]) -> None:
    base = atom(sni_prefixes=["62"], trigger_signals={"a": 1}, mcp_exposed=True, reviewed_at="2026-09-17")
    assert atom_hash(replace(base, **edit)) != atom_hash(base)

  def test_ignores_fields_the_seed_never_writes(self) -> None:
    assert atom_hash(atom(slug="other", frontmatter_version=9)) == atom_hash(atom())

  def test_is_accounteds_hash(self) -> None:
    # JSON.stringify of Accounted's seedColumns. Every atom of its pinned tree hashed to its own manifest's value too; a hash that
    # drifted from it would seed all of them again.
    columns = (
      '{"id":"horizontal/test","tier":"horizontal","title":"Räkna","description":"desc","sni_prefixes":["62"],"trigger_signals":"{\\"areas\\":[\\"moms\\"]}",'
      + '"estimated_tokens":1,"body_path":".claude/skills/test/SKILL.md","body":"rad 1\\nrad 2","parent_atom_id":null,"schema_version":1,"mcp_exposed":true,'
      + '"reviewed_at":null}'
    )
    row = atom(title="Räkna", sni_prefixes=["62"], trigger_signals={"areas": ["moms"]}, body="rad 1\nrad 2")
    assert atom_hash(row) == hashlib.sha256(columns.encode()).hexdigest()


KEPT = atom(id="horizontal/kept", body="kept")
EDITED = atom(id="horizontal/edited", body="edited v2")
RETITLED = atom(id="vertical/retitled", tier="vertical", title="New title")
FRESH = atom(id="modifier/fresh", tier="modifier")
PREVIOUS: Manifest = {
  "horizontal/kept": {"hash": atom_hash(KEPT), "version": 3},
  "horizontal/edited": {"hash": atom_hash(atom(id="horizontal/edited", body="edited v1")), "version": 4},
  "vertical/retitled": {"hash": atom_hash(atom(id="vertical/retitled", tier="vertical", title="Old title")), "version": 2},
  "horizontal/deleted": {"hash": "x", "version": 1},
  "community/withdrawn": {"hash": "x", "version": 5},
  "horizontal/edited/wire-format": {"hash": "x", "version": 2},
}


class TestPlanSeed:
  plan = plan_seed([EDITED, FRESH, KEPT, RETITLED], ["horizontal/edited/wire-format", "horizontal/kept/never-shipped"], PREVIOUS)

  def test_seeds_only_added_and_changed_atoms_metadata_only_edits_included(self) -> None:
    assert self.plan.added == ["modifier/fresh"]
    assert self.plan.changed == ["horizontal/edited", "vertical/retitled"]
    assert [a.id for a in self.plan.upserts] == ["horizontal/edited", "modifier/fresh", "vertical/retitled"]
    assert "'horizontal/kept'" not in build_migration_sql(self.plan.upserts, self.plan.versions, self.plan.withdrawn)

  def test_starts_new_atoms_at_1_bumps_changed_ones_by_one_and_keeps_unchanged_versions(self) -> None:
    assert self.plan.versions == {"horizontal/edited": 5, "modifier/fresh": 1, "horizontal/kept": 3, "vertical/retitled": 3}

  def test_withdraws_removed_community_skills_and_references_now_developer_only_once(self) -> None:
    assert self.plan.removed == ["community/withdrawn", "horizontal/deleted", "horizontal/edited/wire-format"]
    # A deleted non-community file keeps its row; a developer-only file no seed ever shipped has no row to switch off.
    assert self.plan.withdrawn == ["community/withdrawn", "horizontal/edited/wire-format"]

  def test_writes_a_manifest_of_exactly_the_current_atoms_so_the_next_run_sees_no_drift(self) -> None:
    assert sorted(self.plan.manifest) == ["horizontal/edited", "horizontal/kept", "modifier/fresh", "vertical/retitled"]
    assert self.plan.manifest["horizontal/kept"] == PREVIOUS["horizontal/kept"]
    following = plan_seed([EDITED, FRESH, KEPT, RETITLED], ["horizontal/edited/wire-format"], self.plan.manifest)
    assert [following.added, following.changed, following.removed, following.withdrawn, following.upserts] == [[], [], [], [], []]
    assert following.versions == self.plan.versions

  def test_seeds_everything_from_an_empty_manifest(self) -> None:
    first = plan_seed([KEPT, EDITED], [], {})
    assert [a.id for a in first.upserts] == ["horizontal/kept", "horizontal/edited"]
    assert list(first.versions.values()) == [1, 1]


@pytest.fixture
def repo(tmp_path: Path) -> Path:
  """A repository with one skill and one earlier revision."""
  skill = tmp_path / ".claude/skills/swedish-test"
  skill.mkdir(parents=True)
  (skill / "SKILL.md").write_text("---\ndescription: Test skill.\n---\n# Test\n")
  versions = tmp_path / "services/api/migrations/versions"
  versions.mkdir(parents=True)
  (versions.parent / "baseline").mkdir()
  (versions / "0041_before.py").write_text('revision = "0041_before"\ndown_revision = None\n')
  (tmp_path / "scripts").mkdir()
  return tmp_path


class TestTheCommand:
  def test_writes_a_revision_on_the_head_then_nothing_until_a_skill_changes(self, repo: Path) -> None:
    assert generate(repo, check=True) == 1
    assert not load_manifest(repo)
    assert generate(repo, check=False) == 0
    migrations = repo / "services/api/migrations"
    assert 'down_revision: str | None = "0041_before"' in (migrations / "versions/0042_agent_atom_bodies.py").read_text()
    assert [name for _, name, _ in read_statements(migrations / "baseline/0042_agent_atom_bodies.sql")] == ["seed.agent_atom_registry"]
    assert generate(repo, check=True) == 0
    assert generate(repo, check=False) == 0
    assert len(list((migrations / "versions").glob("*.py"))) == 2

    (repo / ".claude/skills/swedish-test/SKILL.md").write_text("---\ndescription: Test skill.\n---\n# Edited\n")
    assert generate(repo, check=True) == 1
    assert generate(repo, check=False) == 0
    assert 'down_revision: str | None = "0042_agent_atom_bodies"' in (migrations / "versions/0043_agent_atom_bodies.py").read_text()
    assert json.loads((repo / "scripts/.skill-body-manifest.json").read_text())["horizontal/swedish-test"]["version"] == 2

  def test_refuses_a_link_to_a_reference_that_does_not_exist(self, repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (repo / ".claude/skills/swedish-test/SKILL.md").write_text("---\ndescription: d\n---\nSee [x](references/gone.md) and `references/gone.md`.\n")
    assert generate(repo, check=False) == 1
    assert capsys.readouterr().err.count("horizontal/swedish-test: references/gone.md") == 1

  def test_refuses_an_empty_seed(self, repo: Path) -> None:
    (repo / ".claude/skills/swedish-test/SKILL.md").unlink()
    assert generate(repo, check=False) == 1
    assert not (repo / "scripts/.skill-body-manifest.json").exists()


class TestTheSeededRegistry:
  def test_the_committed_manifest_and_revisions_match_the_skills(self) -> None:
    """Accounted's CI step `npm run skills:check`. Red after editing an atom: run `python -m api.cli agent generate-skill-bodies`."""
    assert generate(REPO_ROOT, check=True) == 0

  @pytest.mark.asyncio
  async def test_a_migrated_database_holds_every_atom_as_the_repository_has_it(self, session: AsyncSession) -> None:
    rows = await db.rows(
      session,
      """
      SELECT id, tier, title, description, sni_prefixes, trigger_signals, estimated_tokens, body_path, body, parent_atom_id, version
        FROM agent_atom_registry
      """,
    )
    seeded = {row["id"]: row for row in rows}
    manifest = load_manifest(REPO_ROOT)
    agent_atoms = [a for a in discover_atoms(REPO_ROOT) if a.audience == "agent"]
    assert len(agent_atoms) > 100
    for a in agent_atoms:
      expected = {key: getattr(a, key) for key in seeded[a.id] if key != "version"}
      assert seeded[a.id] == {**expected, "version": manifest[a.id]["version"]}, a.id

  @pytest.mark.asyncio
  async def test_a_re_seed_refreshes_content_but_not_the_kill_switch_nor_a_newer_version(self, session: AsyncSession) -> None:
    async def run(sql: str) -> None:
      await (await session.connection()).exec_driver_sql(sql)

    async def stored(column: str) -> Any:
      return (await db.rows(session, f"SELECT {column} AS v FROM agent_atom_registry WHERE id = 'horizontal/test'"))[0]["v"]

    await run(build_migration_sql([atom()], ONE))
    await run("UPDATE agent_atom_registry SET is_active = false, mcp_exposed = false WHERE id = 'horizontal/test'")
    await run(build_migration_sql([atom(body="it's v2 $gb$")], {"horizontal/test": 2}))
    assert [await stored("body"), await stored("is_active"), await stored("mcp_exposed")] == ["it's v2 $gb$", False, False]
    await run(build_migration_sql([atom(body="older")], ONE))
    assert await stored("body") == "it's v2 $gb$"
