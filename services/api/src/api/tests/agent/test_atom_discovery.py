"""Port of scripts/__tests__/atom-discovery.test.ts and of the "reviewed community generation" cases of
scripts/__tests__/community-skills.test.ts (its "public mirror" cases cover scripts/sync-public-skills.ts). The first two
classes read the repository's own .claude/skills."""

from pathlib import Path
from typing import Any

import pytest
import yaml
from api.cli.agent import REPO_ROOT
from api.cli.agent.atom_discovery import DiscoveredAtom, discover_atoms, parse_areas
from api.cli.agent.skill_bodies import build_migration_sql
from api.common.zod import ZodValidationError


@pytest.fixture(scope="module")
def atoms() -> dict[str, DiscoveredAtom]:
  return {atom.id: atom for atom in discover_atoms(REPO_ROOT)}


def write_skill(root: Path, skill: str, reference: str) -> None:
  directory = root / ".claude" / "skills" / "swedish-test"
  (directory / "references").mkdir(parents=True)
  (directory / "SKILL.md").write_text(skill)
  (directory / "references" / "x.md").write_text(reference)


SKILL = "---\nname: swedish-test\ndescription: Test skill.\n---\n\n# Test\n"


class TestReferenceChildren:
  def test_emits_top_level_skills_without_a_parent(self, atoms: dict[str, DiscoveredAtom]) -> None:
    assert atoms["horizontal/swedish-vat"].parent_atom_id is None

  def test_emits_one_child_atom_per_reference_linked_to_its_parent(self, atoms: dict[str, DiscoveredAtom]) -> None:
    child = atoms["horizontal/swedish-vat/vat-compliance-reference"]
    assert (child.parent_atom_id, child.tier) == ("horizontal/swedish-vat", "horizontal")
    assert "# Swedish VAT (Moms) Complete Compliance Reference" in child.body
    assert child.estimated_tokens > 0

  def test_appends_a_loadable_references_footer_to_parents_that_have_references(self, atoms: dict[str, DiscoveredAtom]) -> None:
    body = atoms["horizontal/swedish-vat"].body
    assert "## Loadable references" in body
    assert 'gnubok_load_skill("horizontal/swedish-vat/vat-compliance-reference")' in body

  def test_does_not_put_the_footer_inside_the_children(self, atoms: dict[str, DiscoveredAtom]) -> None:
    assert [a.id for a in atoms.values() if a.parent_atom_id and "## Loadable references" in a.body] == []

  def test_every_childs_parent_is_a_top_level_skill(self, atoms: dict[str, DiscoveredAtom]) -> None:
    children = [a for a in atoms.values() if a.parent_atom_id]
    assert children
    assert all(atoms[str(a.parent_atom_id)].parent_atom_id is None for a in children)


class TestReferenceAudience:
  def test_marks_developer_references_and_keeps_them_out_of_the_parents_footer(self, atoms: dict[str, DiscoveredAtom]) -> None:
    assert atoms["horizontal/swedish-sie-import-export/encoding"].audience == "developer"
    parent = atoms["horizontal/swedish-sie-import-export"]
    assert parent.audience == "agent"
    assert 'gnubok_load_skill("horizontal/swedish-sie-import-export/encoding")' not in parent.body
    assert 'gnubok_load_skill("horizontal/swedish-sie-import-export/validation-rules")' in parent.body
    assert "developer material" in parent.body

  def test_defaults_to_agent_and_leaves_the_footers_of_fully_agent_skills_unchanged(self, atoms: dict[str, DiscoveredAtom]) -> None:
    assert atoms["horizontal/swedish-vat/vat-compliance-reference"].audience == "agent"
    assert "developer material" not in atoms["horizontal/swedish-vat"].body

  def test_rejects_an_unknown_audience(self, tmp_path: Path) -> None:
    write_skill(tmp_path, SKILL, "---\naudience: reviewers\n---\n\n# X\n")
    with pytest.raises(ValueError, match='audience must be "agent" or "developer"'):
      discover_atoms(tmp_path)


class TestReferenceAreas:
  def test_parses_an_inline_list_and_drops_duplicates(self) -> None:
    assert parse_areas("---\nareas: [moms, fakturering, moms]\n---\n\n# X\n", "x.md") == ["moms", "fakturering"]
    assert parse_areas('---\naudience: agent\nareas: ["lon"]\n---\n# X\n', "x.md") == ["lon"]

  def test_treats_a_file_without_frontmatter_or_areas_as_untagged(self) -> None:
    for body in ("# X\n", "---\naudience: agent\n---\n# X\n", "---\nareas: []\n---\n# X\n"):
      assert parse_areas(body, "x.md") == []

  def test_raises_on_an_unknown_area_or_a_value_that_is_no_list(self) -> None:
    with pytest.raises(ValueError, match=r"unknown area\(s\) vat"):
      parse_areas("---\nareas: [moms, vat]\n---\n", "x.md")
    with pytest.raises(ValueError, match="inline list"):
      parse_areas("---\nareas: moms\n---\n", "x.md")

  def test_carries_areas_into_the_childs_trigger_signals(self, atoms: dict[str, DiscoveredAtom]) -> None:
    assert atoms["vertical/konsult-it/invoice-templates"].trigger_signals == {"areas": ["fakturering"]}
    assert atoms["vertical/bygg-hantverk/momsregler"].trigger_signals == {"areas": ["moms", "fakturering"]}
    assert atoms["vertical/bygg-hantverk/praxis"].trigger_signals == {}

  def test_rejects_areas_on_a_developer_reference(self, tmp_path: Path) -> None:
    write_skill(tmp_path, SKILL, "---\naudience: developer\nareas: [moms]\n---\n\n# X\n")
    with pytest.raises(ValueError, match="cannot declare areas"):
      discover_atoms(tmp_path)


class TestFrontmatter:
  """Not in Accounted: the spellings its parser reads."""

  def test_reads_folded_and_quoted_values_and_numbers(self, tmp_path: Path) -> None:
    write_skill(
      tmp_path,
      '---\r\nname: x\r\ntitle: "Egen titel"\r\ndescription: >\r\n  First line.\r\n  Second line.\r\nsni_prefixes: [62.01, \'62.02\']\r\n'
      + "estimated_tokens: 12\r\n---\r\n# Test\r\n",
      "no heading here\n",
    )
    parent, child = discover_atoms(tmp_path)
    assert (parent.title, parent.description, parent.sni_prefixes, parent.estimated_tokens) == (
      "Egen titel",
      "First line. Second line.",
      ["62.01", "62.02"],
      12,
    )
    assert "\r" not in parent.body
    assert (child.title, child.description, child.body_path) == (
      "no heading here",
      "no heading here: reference for Egen titel",
      ".claude/skills/swedish-test/references/x.md",
    )

  def test_skips_a_skill_without_a_description(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write_skill(tmp_path, "---\nname: swedish-test\n---\n# Test\n", "# X\n")
    assert discover_atoms(tmp_path) == []
    assert "missing description" in capsys.readouterr().err


def community(root: Path, slug: str, body: str, **extra: Any) -> None:
  for directory in (".claude/skills", "registry/entries", f"registry/skills/{slug}"):
    (root / directory).mkdir(parents=True, exist_ok=True)
  entry = {"slug": slug, "title": slug, "description": "Reviewed workflow", "kind": "skill", "status": "live", "mcp_exposed": True, "reviewedAt": "2026-09-17"}
  values = {key: value for key, value in {**entry, **extra}.items() if value is not None}
  (root / f"registry/entries/{slug}.mdx").write_text(f"---\n{yaml.safe_dump(values)}---\n\nDescription.\n")
  (root / f"registry/skills/{slug}/SKILL.md").write_text(body)


class TestReviewedCommunityGeneration:
  def test_seeds_developer_and_firm_submissions_through_the_same_generator(self, tmp_path: Path) -> None:
    community(tmp_path, "developer-workflow", "Review the selected transactions.")
    community(tmp_path, "firm-workflow", "Use the approved company mappings.", submissionHash="reviewed-frozen-hash", author="firm-author")
    found = discover_atoms(tmp_path)
    assert [atom.id for atom in found] == ["community/developer-workflow", "community/firm-workflow"]
    assert all(atom.mcp_exposed and atom.reviewed_at == "2026-09-17" for atom in found)
    sql = build_migration_sql(found, {atom.id: 1 for atom in found})
    assert "Review the selected transactions." in sql
    assert "Use the approved company mappings." in sql

  def test_requires_reviewer_metadata_before_mcp_exposure(self, tmp_path: Path) -> None:
    community(tmp_path, "unreviewed", "Body", reviewedAt=None)
    with pytest.raises(ValueError, match="reviewedAt"):
      discover_atoms(tmp_path)

  def test_rejects_raw_tags_in_the_loadable_body_not_only_the_registry_description(self, tmp_path: Path) -> None:
    community(tmp_path, "unsafe", "<script>alert(1)</script>")
    with pytest.raises(ZodValidationError, match="plain Markdown"):
      discover_atoms(tmp_path)

  def test_does_not_expose_archived_or_unexposed_entries(self, tmp_path: Path) -> None:
    community(tmp_path, "archived", "Body", status="archived")
    community(tmp_path, "unexposed", "Body", mcp_exposed=False, reviewedAt=None)
    assert [atom.mcp_exposed for atom in discover_atoms(tmp_path)] == [False, False]

  def test_refuses_an_exposed_entry_without_a_body_or_with_a_date_that_is_no_text(self, tmp_path: Path) -> None:
    community(tmp_path, "workflow", "Body")
    entry = tmp_path / "registry/entries/workflow.mdx"
    entry.write_text(entry.read_text().replace("'2026-09-17'", "2026-09-17"))
    with pytest.raises(ValueError, match="Invalid ISO date"):
      discover_atoms(tmp_path)
    (tmp_path / "registry/skills/workflow/SKILL.md").unlink()
    with pytest.raises(ValueError, match="Missing skill body"):
      discover_atoms(tmp_path)
