"""Port of the "public mirror" cases of scripts/__tests__/community-skills.test.ts (its other cases are in
test_atom_discovery.py) and of scripts/sync-public-skills.ts' command, which had no tests."""

import json
import re
import subprocess
from pathlib import Path

import pytest
from api.agent.skills.community_repo import COMMUNITY_REPO
from api.cli.agent import REPO_ROOT, app, public_skills
from api.cli.agent.public_skills import (
  PUBLIC_REPO,
  PUBLIC_WORKFLOW_SKILLS,
  ReadmeSkill,
  public_readme,
  public_skill_files,
  repo_only_skills,
  skill_summary,
  stamp_mit,
  sync_public_skills,
)
from typer.testing import CliRunner

START_COMPANY = ".claude/skills/accounted-start-company/SKILL.md"
VAT = ".claude/skills/swedish-vat/SKILL.md"


@pytest.fixture(scope="module")
def source(tmp_path_factory: pytest.TempPathFactory) -> Path:
  """This repository's own skills, with a start-company skill until public_api.package.12 ships the real one."""
  root = tmp_path_factory.mktemp("source")
  (root / ".claude").symlink_to(REPO_ROOT / ".claude")
  skill = root / "skills" / "accounted-start-company" / "SKILL.md"
  skill.parent.mkdir(parents=True)
  skill.write_text(
    "---\nname: accounted-start-company\ndescription: >\n  Help a founder start a Swedish aktiebolag (limited company)\n"
    + "  and get it running. Use when the user wants to start a company.\n---\n\n# Start a company\n"
  )
  return root


@pytest.fixture
def target(tmp_path: Path) -> Path:
  directory = tmp_path / "public"
  directory.mkdir()
  return directory


def rows(readme: str) -> list[str]:
  return [line for line in readme.split("\n") if line.startswith("| [`")]


class TestPublicMirror:
  def test_stamps_mit_without_breaking_the_frontmatter(self) -> None:
    assert stamp_mit("---\nname: swedish-test\n---\n# Test\n").startswith("---\nname: swedish-test\n---\n<!-- SPDX")
    assert re.fullmatch(r"<!-- SPDX.*-->\n# Test\n", stamp_mit("# Test\r\n"))

  def test_mirrors_the_skills_and_references_without_drift_and_detects_edits(self, source: Path, target: Path) -> None:
    files = public_skill_files(source)
    assert ".claude/skills/swedish-vat/references/vat-compliance-reference.md" in files
    assert [file for file in files if "industry/" in file] == []
    assert sync_public_skills(source, target) == list(files)
    assert sync_public_skills(source, target, check=True) == []
    assert {file: (target / file).read_bytes().decode() for file in files} == files
    (target / VAT).write_text("Drift")
    assert sync_public_skills(source, target, check=True) == [VAT]
    assert (target / VAT).read_text() == "Drift"

  def test_cuts_a_description_to_one_table_row(self) -> None:
    assert skill_summary("Swedish VAT (moms) compliance reference. Covers momsredovisning.") == "Swedish VAT (moms) compliance reference"
    assert skill_summary("Mileage incl. förmånsbil and the 2012:1 rule") == "Mileage incl. förmånsbil and the 2012:1 rule"
    cut = skill_summary(f"Reporting: structure ({'noter, ' * 12}underskrifter), filing (deadlines, {'fees, ' * 20}audit)")
    assert cut.endswith("underskrifter)")
    assert len(cut) <= 160
    assert skill_summary("ord " * 50) == ("ord " * 40).strip()

  def test_lists_every_mirrored_skill_in_the_readme_with_an_install_line(self, source: Path) -> None:
    files = public_skill_files(source)
    readme = files["README.md"]
    assert PUBLIC_REPO == COMMUNITY_REPO
    assert f"npx skills add {PUBLIC_REPO}" in readme
    skills = [file for file in files if re.fullmatch(r"\.claude/skills/[a-z0-9-]+/SKILL\.md", file)]
    assert skills
    assert [file for file in skills if f"]({file}) | " not in readme] == []
    listed = rows(readme)
    assert len(listed) == len(skills)
    assert all(0 < len(row[row.index(") | ") + 4 : -2]) <= 160 for row in listed)

  def test_publishes_the_start_company_skill_stamped_and_listed_first(self, source: Path, target: Path) -> None:
    assert PUBLIC_WORKFLOW_SKILLS == ("accounted-start-company",)
    sync_public_skills(source, target)
    assert (target / START_COMPANY).read_text() == stamp_mit((source / "skills/accounted-start-company/SKILL.md").read_text())
    readme = (target / "README.md").read_text()
    summary = "Help a founder start a Swedish aktiebolag (limited company) and get it running"
    assert rows(readme)[0] == f"| [`accounted-start-company`]({START_COMPANY}) | {summary} |"
    assert "Also in this repository" not in readme
    assert START_COMPANY in json.loads((target / ".accounted-skills-mirror.json").read_text())
    assert sync_public_skills(source, target, check=True) == []

  @pytest.mark.needs_stub("api.corporate.formation.start_company_skill.read_start_company_skill (public_api.package.12)")
  def test_publishes_this_repositorys_own_start_company_skill(self) -> None:
    assert START_COMPANY in public_skill_files(REPO_ROOT)

  def test_keeps_a_skill_that_lives_only_in_the_public_repository(self, source: Path, target: Path) -> None:
    own = target / ".claude/skills/swedish-industry-test"
    (own / "references").mkdir(parents=True)
    body = "---\nname: swedish-industry-test\ndescription: >\n  Accounting for a test trade. Covers | pipes and more.\n---\n# Written here\n"
    (own / "SKILL.md").write_text(body)
    (own / "references/detail.md").write_text("Detail")
    sync_public_skills(source, target)
    readme = (target / "README.md").read_text()
    assert "| [`swedish-industry-test`](.claude/skills/swedish-industry-test/SKILL.md) | Accounting for a test trade |" in readme
    assert 0 < readme.index("### Also in this repository") < readme.index("## Community")
    assert (own / "SKILL.md").read_text() == body
    assert (own / "references/detail.md").read_text() == "Detail"
    assert "swedish-industry-test" not in (target / ".accounted-skills-mirror.json").read_text()
    assert sync_public_skills(source, target, check=True) == []

  def test_keeps_a_pipe_from_splitting_a_table_row(self) -> None:
    assert r"| [`a`](a/SKILL.md) | Debit \| credit |" in public_readme([ReadmeSkill("a", "a/SKILL.md", "Debit | credit")])

  def test_leaves_the_readme_alone_without_such_a_skill(self, source: Path, target: Path) -> None:
    sync_public_skills(source, target)
    assert "Also in this repository" not in (target / "README.md").read_text()

  def test_reads_only_real_skill_folders_as_repository_only_skills(self, target: Path, tmp_path: Path) -> None:
    skills = target / ".claude/skills"
    assert repo_only_skills(target, set()) == []
    for folder, content in {
      "swedish-own": "---\nname: swedish-own\ndescription: Written in the public repository.\n---\nBody\n",
      "swedish-vat": "---\nname: swedish-vat\ndescription: Mirrored.\n---\nBody\n",
      "wrong-name": "---\nname: another-name\ndescription: The name is not the folder.\n---\nBody\n",
      "no-description": "---\nname: no-description\n---\nBody\n",
      "no-frontmatter": "# Just a heading\n",
      "broken-yaml": "---\nname: [broken\n---\nBody\n",
    }.items():
      (skills / folder).mkdir(parents=True)
      (skills / folder / "SKILL.md").write_text(content)
    (skills / "empty-folder").mkdir()
    (tmp_path / "SKILL.md").write_text("---\nname: linked\ndescription: Outside the repository.\n---\nBody\n")
    (skills / "linked").symlink_to(tmp_path)
    assert repo_only_skills(target, {VAT}) == [ReadmeSkill("swedish-own", ".claude/skills/swedish-own/SKILL.md", "Written in the public repository.")]

  def test_refuses_the_source_checkout_as_a_destination(self) -> None:
    for inside in (REPO_ROOT, REPO_ROOT / "docs"):
      with pytest.raises(ValueError, match="separate"):
        sync_public_skills(REPO_ROOT, inside)

  def test_refuses_a_destination_symlink_into_the_source_checkout(self, target: Path) -> None:
    (target / "source-link").symlink_to(REPO_ROOT)
    with pytest.raises(ValueError, match="separate"):
      sync_public_skills(REPO_ROOT, target / "source-link")


class TestWhatItMayTouch:
  def test_removes_a_file_it_wrote_before_and_no_longer_writes(self, source: Path, target: Path) -> None:
    gone = target / ".claude/skills/swedish-gone/SKILL.md"
    gone.parent.mkdir(parents=True)
    gone.write_text("Old")
    (target / ".accounted-skills-mirror.json").write_text(json.dumps([gone.relative_to(target).as_posix()]))
    assert sync_public_skills(source, target)[-1] == ".claude/skills/swedish-gone/SKILL.md"
    assert not gone.exists()

  def test_refuses_a_manifest_that_names_another_file(self, source: Path, target: Path) -> None:
    for name in ("CONTRIBUTING.md", ".claude/skills/swedish-vat/references/../../x.md"):
      (target / ".accounted-skills-mirror.json").write_text(json.dumps([name]))
      with pytest.raises(ValueError, match="Unmanaged target"):
        sync_public_skills(source, target, check=True)

  def test_refuses_to_write_through_a_symlink(self, source: Path, target: Path, tmp_path: Path) -> None:
    (tmp_path / "elsewhere").mkdir()
    (target / ".claude").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(ValueError, match="Refusing symlink target"):
      sync_public_skills(source, target)
    assert list((tmp_path / "elsewhere").iterdir()) == []


class TestCommand:
  @pytest.fixture(autouse=True)
  def checkout(self, source: Path, target: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("api.cli.agent.REPO_ROOT", source)
    for role in ("AUTHOR", "COMMITTER"):
      monkeypatch.setenv(f"GIT_{role}_NAME", "Sync")
      monkeypatch.setenv(f"GIT_{role}_EMAIL", "sync@example.test")
    self.target = target
    self.git("init", "-q")

  def git(self, *args: str) -> str:
    return subprocess.run(["git", "-C", str(self.target), *args], check=True, capture_output=True, text=True).stdout

  def run(self, *options: str) -> tuple[int, str]:
    result = CliRunner().invoke(app, ["sync-public-skills", "--target", str(self.target), *options])
    return result.exit_code, result.output

  def test_check_writes_nothing_and_fails_on_drift(self, source: Path) -> None:
    count = len(public_skill_files(source))
    assert self.run("--check", "--commit") == (1, f"{count} changed mirror files\n")
    assert not (self.target / "README.md").exists()

  def test_commits_only_the_mirrors_files(self) -> None:
    (self.target / "notes.txt").write_text("Mine")
    assert self.run("--commit")[0] == 0
    assert self.git("log", "--format=%s") == "chore: sync canonical Swedish accounting skills\n"
    assert self.git("status", "--short") == "?? notes.txt\n"
    assert self.run("--check") == (0, "0 changed mirror files\n")
    assert self.run("--commit")[0] == 0
    assert self.git("rev-list", "--count", "HEAD") == "1\n"

  def test_refuses_to_commit_on_top_of_staged_changes(self) -> None:
    (self.target / "notes.txt").write_text("Mine")
    self.git("add", "notes.txt")
    assert self.run("--commit")[0] == 1
    assert not (self.target / "README.md").exists()

  def test_says_why_it_refused(self, tmp_path: Path) -> None:
    result = CliRunner().invoke(app, ["sync-public-skills", "--target", str(tmp_path / "missing")])
    assert (result.exit_code, "missing" in result.output) == (1, True)
    assert public_skills.MANIFEST == ".accounted-skills-mirror.json"
