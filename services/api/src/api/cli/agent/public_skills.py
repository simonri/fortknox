"""The public mirror of the Swedish accounting skills (port of scripts/sync-public-skills.ts): the swedish-* skills, the
start-company workflow skill, a README and the licence, written to a checkout of the public repository. Writes and, when asked,
commits there; never pushes.
"""

import json
import re
import subprocess
from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import yaml

from api.agent.skills.community_repo import COMMUNITY_REPO, COMMUNITY_SITE, CoreLoader
from api.cli.agent.atom_discovery import discover_atoms
from api.common.js_regex import js_re
from api.common.zod import js_trim

# The public repository the mirror is pushed to, and the name its install lines use.
PUBLIC_REPO: Final = COMMUNITY_REPO
# Workflow skills under skills/ the mirror also publishes, each at .claude/skills/<name>/SKILL.md.
PUBLIC_WORKFLOW_SKILLS: Final = ("accounted-start-company",)

# The list of files the last sync wrote. The name is the public repository's: another would orphan the files listed there.
MANIFEST: Final = ".accounted-skills-mirror.json"
_HEADER: Final = "<!-- SPDX-License-Identifier: MIT; Copyright (c) Accounted contributors. Generated mirror; edit the Fortknox source. -->\n"
_SUMMARY_MAX: Final = 160
_LICENSE: Final = """MIT License

Copyright (c) Accounted contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""


@dataclass(frozen=True, slots=True)
class ReadmeSkill:
  name: str
  path: str
  description: str


# ── The README ──────────────────────────────────────────────────────────────────────────────────────────────────

_WHITESPACE = js_re(r"\s+")
_SENTENCE_END = js_re(r"\.\s+(?=[A-ZÅÄÖ])")


def skill_summary(description: str) -> str:
  """One table row's worth of a skill description: its first sentence, cut to fit in 160 characters at the last comma that leaves
  no parenthesis open (or, with no such comma, at the last word). A period inside a sentence ("incl. x", "2012:1") is not a stop;
  only one followed by a capital is."""
  flat = js_trim(_WHITESPACE.sub(" ", description))
  stop = _SENTENCE_END.search(flat)
  sentence = (flat[: stop.start()] if stop else flat).removesuffix(".")
  if len(sentence) <= _SUMMARY_MAX:
    return sentence
  cut = sentence[:_SUMMARY_MAX]
  comma = cut.rfind(",")
  while comma > 0:
    head = cut[:comma]
    if head.count("(") == head.count(")"):
      return head
    comma = cut.rfind(",", 0, comma)
  return cut[: cut.rfind(" ")]


def _row(skill: ReadmeSkill) -> str:
  return f"| [`{skill.name}`]({skill.path}) | {skill_summary(skill.description).replace('|', r'\|')} |"


def public_readme(skills: Sequence[ReadmeSkill], repo_only: Sequence[ReadmeSkill] = ()) -> str:
  """What the skills are, one install line per way in, and every skill in a table. `repo_only` are skills that live in the public
  repository and are not generated from here; they get a table of their own so a sync never drops them from the list."""
  also = [
    "### Also in this repository",
    "",
    "Skills written in this repository, not generated from Fortknox's source.",
    "",
    "| Skill | Covers |",
    "| --- | --- |",
    *map(_row, repo_only),
    "",
  ]
  return "\n".join(
    [
      "# Swedish accounting skills",
      "",
      "Agent skills for Swedish bookkeeping law, tax and reporting: reference knowledge an AI agent loads when the question comes up.",
      "They work in any agent that reads the Agent Skills format (Claude Code, Codex, Cursor, OpenClaw and others) and need no Fortknox account.",
      "",
      "## Install",
      "",
      "```bash",
      f"npx skills add {PUBLIC_REPO}                      # choose from the list",
      f"npx skills add {PUBLIC_REPO} --skill swedish-vat  # one skill",
      f"npx skills add {PUBLIC_REPO} -a codex             # into one agent: claude-code, codex, cursor, openclaw, ...",
      "```",
      "",
      "Or clone the repository: Claude Code loads `.claude/skills/` when you work inside the directory.",
      "",
      "## Skills",
      "",
      "| Skill | Covers |",
      "| --- | --- |",
      *map(_row, skills),
      "",
      *(also if repo_only else []),
      "## Community",
      "",
      "Instructions shared by Fortknox's users and others live in [`community/`](community/README.md): workflows, knowledge and analyses, each reviewed by Fortknox before it is merged.",  # noqa: E501
      f"Browse them at [accounted.se/instruktioner]({COMMUNITY_SITE}/instruktioner). To share your own, see [CONTRIBUTING.md](CONTRIBUTING.md).",
      "",
      "## Source",
      "",
      "Generated from Fortknox's canonical Swedish accounting skills.",
      "Edit the source in simonri/fortknox; the skill files in this repository are a read-only mirror.",
      "",
      "For live corrected instructions, connect your AI to Fortknox over MCP.",
      "A checkout is a snapshot and does not receive withdrawals until updated.",
      "",
      "## License",
      "",
      "MIT. See [LICENSE](LICENSE).",
      "",
    ]
  )


# ── The files ───────────────────────────────────────────────────────────────────────────────────────────────────

_FRONTMATTER = re.compile(r"\A---\n([\s\S]*?)\n---\n")
# A Swedish reference skill with its references; the listed workflow skills are the other files the mirror writes.
_REFERENCE_PATH = re.compile(r"\.claude/skills/swedish-[a-z0-9-]+/(SKILL\.md|references/[a-zA-Z0-9_./-]+\.md)")
_SKILL_FOLDER = re.compile(r"[a-z0-9][a-z0-9-]*")


def _read(path: Path) -> str:
  return path.read_bytes().decode("utf-8", "replace")


def stamp_mit(body: str) -> str:
  """The licence header after the frontmatter, which must stay first in the file."""
  normalized = body.replace("\r\n", "\n")
  frontmatter = _FRONTMATTER.match(normalized)
  end = frontmatter.end() if frontmatter else 0
  return normalized[:end] + _HEADER + normalized[end:]


def _workflow_path(name: str) -> str:
  return f".claude/skills/{name}/SKILL.md"


def _is_mirrored_skill_path(path: str) -> bool:
  if ".." in path:
    return False
  return _REFERENCE_PATH.fullmatch(path) is not None or path in map(_workflow_path, PUBLIC_WORKFLOW_SKILLS)


def _skill_frontmatter(text: str) -> tuple[str, str] | None:
  """The name and description in a SKILL.md's frontmatter, or None when either is missing or unreadable."""
  frontmatter = _FRONTMATTER.match(text.replace("\r\n", "\n"))
  if not frontmatter:
    return None
  try:
    meta = yaml.load(frontmatter[1], Loader=CoreLoader)
  except yaml.YAMLError:
    return None
  if not isinstance(meta, dict):
    return None
  name, description = meta.get("name"), meta.get("description")
  if not isinstance(name, str) or not isinstance(description, str) or not js_trim(description):
    return None
  return name, description


def public_skill_files(root: Path, repo_only: Sequence[ReadmeSkill] = ()) -> dict[str, str]:
  """Every file of the mirror by its path there."""
  files: dict[str, str] = {}
  skills: list[ReadmeSkill] = []
  for name in PUBLIC_WORKFLOW_SKILLS:
    body = _read(root / "skills" / name / "SKILL.md")
    meta = _skill_frontmatter(body)
    if meta is None or meta[0] != name:
      raise ValueError(f"skills/{name}/SKILL.md needs name: {name} and a description")
    files[_workflow_path(name)] = stamp_mit(body)
    skills.append(ReadmeSkill(name, _workflow_path(name), meta[1]))
  for atom in discover_atoms(root):
    if atom.tier != "horizontal":
      continue
    path = atom.body_path
    if _REFERENCE_PATH.fullmatch(path) is None or ".." in path:
      raise ValueError(f"Unsafe source path: {path}")
    files[path] = stamp_mit(_read(root / path))
    if not atom.parent_atom_id:
      skills.append(ReadmeSkill(atom.slug, path, atom.description))
  files["LICENSE"] = _LICENSE
  files["README.md"] = public_readme(skills, repo_only)
  files[MANIFEST] = json.dumps(sorted(files), indent=2, ensure_ascii=False) + "\n"
  return files


def repo_only_skills(target: Path, managed: AbstractSet[str]) -> list[ReadmeSkill]:
  """Skills that live only in the public repository: a folder under .claude/skills whose SKILL.md the mirror neither writes now
  nor wrote before (`managed` holds both). Read, never written. A folder without a readable name and description is left out."""
  directory = target / ".claude" / "skills"
  found: list[ReadmeSkill] = []
  for entry in directory.iterdir() if directory.exists() else ():
    path = f".claude/skills/{entry.name}/SKILL.md"
    file = entry / "SKILL.md"
    if entry.is_symlink() or not entry.is_dir() or not _SKILL_FOLDER.fullmatch(entry.name) or path in managed:
      continue
    if file.is_symlink() or not file.is_file():
      continue
    meta = _skill_frontmatter(_read(file))
    if meta is not None and meta[0] == entry.name:
      found.append(ReadmeSkill(entry.name, path, meta[1]))
  return sorted(found, key=lambda skill: skill.name)


# ── The sync ────────────────────────────────────────────────────────────────────────────────────────────────────


def _safe_path(target: Path, file: str) -> Path:
  if file not in ("README.md", "LICENSE", MANIFEST) and not _is_mirrored_skill_path(file):
    raise ValueError(f"Unmanaged target: {file}")
  part = target
  for segment in file.split("/"):
    part = part / segment
    if part.is_symlink():
      raise ValueError(f"Refusing symlink target: {file}")
  return part


def sync_public_skills(root: Path, target: Path, *, check: bool = False) -> list[str]:
  """Brings the checkout at `target` to the mirror and answers the files that differed; with `check`, writes nothing."""
  # The destination itself is resolved too: a symlink outside the checkout must never turn this into a write to its source.
  target, source = target.resolve(strict=True), root.resolve(strict=True)
  if target.is_relative_to(source):
    raise ValueError("Use a separate public-repo checkout or temporary directory")
  manifest = target / MANIFEST
  previous: list[str] = json.loads(_read(manifest)) if manifest.exists() else []
  files = public_skill_files(root)
  if repo_only := repo_only_skills(target, {*files, *previous}):
    files = public_skill_files(root, repo_only)
  changed: list[str] = []
  for file in dict.fromkeys([*files, *previous]):
    output = _safe_path(target, file)
    desired = files.get(file)
    current = _read(output) if output.exists() else None
    if current == desired:
      continue
    changed.append(file)
    if check:
      continue
    if desired is None:
      output.unlink()
    else:
      output.parent.mkdir(parents=True, exist_ok=True)
      output.write_bytes(desired.encode())
  return changed


def sync(root: Path, target: Path, *, check: bool, commit: bool) -> tuple[list[str], int]:
  """main(): the files that changed and the exit code. With `commit` they become one commit in the checkout, which must have
  nothing staged."""

  def git(*args: str) -> None:
    subprocess.run(["git", "-C", str(target), *args], check=True)

  commit = commit and not check
  if commit:
    git("diff", "--cached", "--quiet")
  changed = sync_public_skills(root, target, check=check)
  if commit and changed:
    git("add", "--", *changed)
    git("commit", "-m", "chore: sync canonical Swedish accounting skills")
  return changed, 1 if check and changed else 0
