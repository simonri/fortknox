"""Shared atom discovery and SKILL.md frontmatter parsing (ports of scripts/lib/atom-discovery.ts and community-skills.ts).

Used by skill_bodies (emits the seed revision that is the only path into agent_atom_registry), the public skills sync and the
tests. Keeping discovery in one place means they can never drift on which skills count as atoms, how titles and tokens are
derived, or how frontmatter is read.

Tiers discovered (the curated set; other Claude Code skills are not matched here, so they never become atoms):
  horizontal  .claude/skills/swedish-*/SKILL.md        regulatory
  vertical    .claude/skills/industry/<slug>/SKILL.md  industry
  modifier    .claude/skills/modifier/<slug>/SKILL.md  cross-cutting
  community   registry/entries/<slug>.mdx with registry/skills/<slug>/SKILL.md
"""

import math
import re
import sys
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Literal, cast

import yaml

from api.agent.skills.areas import AREAS, Area, is_area
from api.agent.skills.community_repo import CoreLoader
from api.agent.skills.validation import SkillBody
from api.common.invariants.iso_date import is_iso_date_shaped
from api.common.js_json import js_to_number
from api.common.js_regex import js_re
from api.common.zod import js_trim, parse

type Tier = Literal["horizontal", "vertical", "modifier", "community"]

# Who a knowledge file is written for. `agent` (the default) ships to the registry and is loadable over MCP. `developer` is
# material for people building the product (file formats, network plumbing, vendor pricing): it stays in the repo and the
# public mirror but never reaches an agent's context. Declared per reference file as `audience: developer`.
type Audience = Literal["agent", "developer"]


@dataclass(frozen=True, slots=True)
class DiscoveredAtom:
  # Stable id shaped as "<tier>/<slug>" (e.g. "horizontal/swedish-vat").
  id: str
  tier: Tier
  slug: str
  title: str
  description: str
  # Over the body that is loaded, never its references: they are budgeted on rows of their own.
  estimated_tokens: int | float
  # Repo-relative path to the body source: SKILL.md, or the references/*.md file of a reference child.
  body_path: str
  # A top-level skill: the SKILL.md content, frontmatter included, with a "Loadable references" footer when it has any.
  # A reference child: the references/*.md content.
  body: str
  # None for a top-level skill. Reference rows are hidden from every catalog by a `parent_atom_id IS NULL` filter: they
  # reach the model only through gnubok_load_skill(<child id>) after the parent is loaded.
  parent_atom_id: str | None = None
  sni_prefixes: list[str] = field(default_factory=list)
  trigger_signals: dict[str, Any] = field(default_factory=dict)
  # Always `agent` for top-level skills; reference files may declare `developer`.
  audience: Audience = "agent"
  # Version declared in frontmatter, or 1. The seed's version comes from the manifest instead.
  frontmatter_version: int | float = 1
  schema_version: int = 1
  # None means the column's default, true.
  mcp_exposed: bool | None = None
  reviewed_at: str | None = None


def utf16_length(text: str) -> int:
  """String.prototype.length."""
  return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _read(path: Path) -> str:
  # CRLF to LF, so parsing and the inlined bodies do not depend on the checkout.
  return path.read_bytes().decode("utf-8", "replace").replace("\r\n", "\n")


def _js_sorted(paths: list[Path]) -> list[Path]:
  return sorted(paths, key=str)


# ── Frontmatter ─────────────────────────────────────────────────────────────────────────────────────────────────
# Only the keys below are read, line by line rather than as YAML, as Accounted reads them.

_FRONTMATTER = re.compile(r"\A---\n([\s\S]*?)\n---")


@dataclass(frozen=True, slots=True)
class _Frontmatter:
  raw: str
  title: str | None
  description: str | None
  tier: str | None
  sni_prefixes: list[str] | None
  estimated_tokens: int | float | None
  version: int | float | None


def _extract_frontmatter(content: str) -> _Frontmatter | None:
  match = _FRONTMATTER.match(content)
  if not match:
    return None
  raw = match[1]
  return _Frontmatter(
    raw=raw,
    title=_parse_scalar(raw, "title"),
    description=_parse_scalar(raw, "description"),
    tier=_parse_scalar(raw, "tier"),
    sni_prefixes=_parse_array(raw, "sni_prefixes"),
    estimated_tokens=_parse_number(raw, "estimated_tokens"),
    version=_parse_number(raw, "version"),
  )


def _parse_scalar(raw: str, key: str) -> str | None:
  """`key: value`, `key: "quoted"`, `key: >` folded and `key: |` literal."""
  inline = re.search(rf"^{key}:\s*(.*)$", raw, re.MULTILINE)
  if not inline:
    return None
  head = js_trim(inline[1])
  if head in (">", "|", ">-", "|-"):
    lines: list[str] = []
    for line in raw[inline.end() :].split("\n"):
      if not line:
        continue
      if js_trim(line[0]):
        break
      lines.append(js_trim(line))
    return (" " if head.startswith(">") else "\n").join(lines)
  return _unquote(head)


def _parse_number(raw: str, key: str) -> int | float | None:
  value = _parse_scalar(raw, key)
  number = math.nan if value is None else js_to_number(value)
  if not math.isfinite(number):
    return None
  return int(number) if number == int(number) else number


def _parse_array(raw: str, key: str) -> list[str] | None:
  inline = re.search(rf"^{key}:\s*\[(.*)\]\s*$", raw, re.MULTILINE)
  return [value for part in inline[1].split(",") if (value := _unquote(js_trim(part)))] if inline else None


def _unquote(s: str) -> str:
  return s[1:-1] if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")) else s


def estimate_tokens(text: str) -> int:
  """Characters / 4, Anthropic's guidance for English; Swedish text runs higher."""
  return math.ceil(utf16_length(text) / 4)


def derive_title(slug: str) -> str:
  """'swedish-vat' is 'Swedish VAT'; 'swedish-year-end-closing' is 'Swedish Year End Closing'."""
  return " ".join(w.upper() if w in ("vat", "sru", "sie") else w[:1].upper() + w[1:] for w in slug.split("-"))


# ── Discovery ───────────────────────────────────────────────────────────────────────────────────────────────────


def discover_atoms(root: Path) -> list[DiscoveredAtom]:
  """discoverAtoms: one atom per skill and reference under `<root>/.claude/skills/`, plus the community registry's, sorted by
  id. A skill without frontmatter or a description is skipped with a warning."""
  atoms: list[DiscoveredAtom] = []
  for entry in (root / ".claude" / "skills").iterdir():
    if entry.is_symlink() or not entry.is_dir():
      continue
    if entry.name.startswith("swedish-"):
      atoms += _read_atom(root, "horizontal", entry)
    elif entry.name in ("industry", "modifier"):
      for sub in entry.iterdir():
        if sub.is_dir() and not sub.is_symlink():
          atoms += _read_atom(root, "vertical" if entry.name == "industry" else "modifier", sub)
  atoms += discover_community_skills(root)
  return sorted(atoms, key=lambda a: a.id)


def _read_atom(root: Path, tier: Tier, directory: Path) -> list[DiscoveredAtom]:
  """One skill directory: a top-level atom, and a child atom per references/*.md file."""
  skill_path = directory / "SKILL.md"
  if not skill_path.exists():
    return []
  relative = skill_path.relative_to(root).as_posix()
  content = _read(skill_path)
  frontmatter = _extract_frontmatter(content)
  if not frontmatter or not frontmatter.description:
    print(f"  skipped {relative}: {'missing description' if frontmatter else 'no frontmatter'}", file=sys.stderr)
    return []

  slug = directory.name
  parent_id = f"{tier}/{slug}"
  atom_tier = cast(Tier, frontmatter.tier if frontmatter.tier is not None else tier)
  references = _read_reference_files(directory)
  for_agents = [r for r in references if r.audience == "agent"]
  # The SKILL.md names references/*.md paths that are dead at runtime. The footer turns them into ids the model can load.
  body = content + _references_footer(parent_id, for_agents, len(references) - len(for_agents)) if references else content
  title = frontmatter.title if frontmatter.title is not None else derive_title(slug)

  parent = DiscoveredAtom(
    id=parent_id,
    tier=atom_tier,
    slug=slug,
    title=title,
    description=frontmatter.description,
    sni_prefixes=frontmatter.sni_prefixes or [],
    estimated_tokens=frontmatter.estimated_tokens if frontmatter.estimated_tokens is not None else estimate_tokens(body),
    body_path=relative,
    body=body,
    frontmatter_version=frontmatter.version if frontmatter.version is not None else 1,
  )
  return [
    parent,
    *(
      DiscoveredAtom(
        id=f"{parent_id}/{r.slug}",
        tier=atom_tier,
        slug=f"{slug}/{r.slug}",
        title=r.descriptor or derive_title(r.slug),
        description=f"{r.descriptor}: reference for {title}" if r.descriptor else f"Reference for {title}",
        # A section's areas route it to the flows that work in them (api.agent.skills.agent_bundle).
        trigger_signals={"areas": r.areas} if r.areas else {},
        estimated_tokens=estimate_tokens(r.body),
        body_path=r.path.relative_to(root).as_posix(),
        body=r.body,
        parent_atom_id=parent_id,
        audience=r.audience,
      )
      for r in references
    ),
  ]


# ── References ──────────────────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _Reference:
  path: Path
  # As the SKILL.md router writes it, e.g. "references/bfl-bfnar.md".
  relative: str
  # The child id's last part, e.g. "bfl-bfnar".
  slug: str
  body: str
  # The first ATX heading, or the first line: a label for people.
  descriptor: str
  audience: Audience
  areas: list[Area]


def _read_reference_files(directory: Path) -> list[_Reference]:
  base = directory / "references"
  files = [p for p in base.rglob("*") if p.is_file() and not p.is_symlink() and p.name.lower().endswith(".md")]
  out: list[_Reference] = []
  for path in _js_sorted(files):
    body = _read(path)
    relative = path.relative_to(base).as_posix()
    audience = _parse_audience(body, path)
    areas = parse_areas(body, str(path))
    if audience == "developer" and areas:
      raise ValueError(f"{path}: a developer reference never reaches a flow, so it cannot declare areas")
    slug = re.sub(r"\.md\Z", "", relative, flags=re.IGNORECASE).replace("/", "-")
    out.append(_Reference(path, f"references/{relative}", slug, body, _first_heading_or_line(body), audience, areas))
  return out


def _parse_audience(body: str, path: Path) -> Audience:
  frontmatter = _extract_frontmatter(body)
  value = _parse_scalar(frontmatter.raw, "audience") if frontmatter else None
  if value is None or value == "agent":
    return "agent"
  if value == "developer":
    return "developer"
  raise ValueError(f'{path}: audience must be "agent" or "developer", got "{value}"')


def parse_areas(body: str, path: str) -> list[Area]:
  """`areas: [moms, fakturering]` from a reference file's frontmatter, in the fixed set of api.agent.skills.areas. An unknown
  area raises: a typo would otherwise silently keep a section away from the flow it was written for."""
  frontmatter = _extract_frontmatter(body)
  if not frontmatter or not re.search(r"^areas:", frontmatter.raw, re.MULTILINE):
    return []
  values = _parse_array(frontmatter.raw, "areas")
  if values is None:
    raise ValueError(f"{path}: areas must be an inline list, e.g. areas: [moms, fakturering]")
  unknown = [v for v in values if not is_area(v)]
  if unknown:
    raise ValueError(f"{path}: unknown area(s) {', '.join(unknown)}; allowed: {', '.join(AREAS)}")
  return cast(list[Area], list(dict.fromkeys(values)))


_HEADING = js_re(r"^#{1,3}\s+(.+?)\s*#*$")


def _first_heading_or_line(markdown: str) -> str:
  lines = [js_trim(line) for line in markdown.split("\n")]
  heading = next((h for line in lines if (h := _HEADING.search(line))), None)
  if heading:
    return js_trim(heading[1])
  return next((line[:100] for line in lines if line), "")


def _references_footer(parent_id: str, references: list[_Reference], developer_only: int) -> str:
  lines = [
    "",
    "---",
    "",
    "## Loadable references",
    "",
    "The reference files named above are NOT included in this body. When a question genuinely needs that depth, load the specific one on demand with `gnubok_load_skill`, and only then:",  # noqa: E501
    "",
  ]
  for r in references:
    label = f": {r.descriptor}" if r.descriptor else ""
    lines.append(f'- `{r.relative}` → `gnubok_load_skill("{parent_id}/{r.slug}")`{label}')
  if developer_only > 0:
    lines += [
      "",
      "Any other reference file named above is developer material (file formats, integration plumbing) and is not loadable here. Answer from this skill and the references listed, or say what you cannot settle.",  # noqa: E501
    ]
  return "\n" + "\n".join(lines) + "\n"


# ── The community registry ──────────────────────────────────────────────────────────────────────────────────────

_ENTRY_FILE = re.compile(r"[a-z0-9][a-z0-9-]*\.mdx?")
ENTRY_FRONTMATTER = re.compile(r"\A---\r?\n([\s\S]*?)\r?\n---")


class RegistryLoader(CoreLoader):
  """js-yaml's reading of a registry entry. Of the scalars that are not text only the booleans matter (mcp_exposed)."""


RegistryLoader.add_constructor("!core-bool", lambda _loader, node: node.value.lower() == "true")


def iso_date(value: object) -> str:
  """z.iso.date(): a calendar date that exists, as text."""
  if not isinstance(value, str) or not is_iso_date_shaped(value):
    raise ValueError("Invalid ISO date")
  try:
    date.fromisoformat(value)
  except ValueError as e:
    raise ValueError("Invalid ISO date") from e
  return value


def _text(value: object, name: str, maximum: int) -> str:
  if not isinstance(value, str) or not 1 <= utf16_length(value) <= maximum:
    raise ValueError(f"{name} must be 1 to {maximum} characters")
  return value


def discover_community_skills(root: Path) -> list[DiscoveredAtom]:
  """discoverCommunitySkills: reviewed registry entries that have a body. Private submissions end up on this path too."""
  directory = root / "registry" / "entries"
  files = _js_sorted(list(directory.iterdir())) if directory.exists() else []
  atoms: list[DiscoveredAtom] = []
  for file in files:
    if not _ENTRY_FILE.fullmatch(file.name):
      continue
    frontmatter = ENTRY_FRONTMATTER.match(file.read_bytes().decode("utf-8", "replace"))
    if not frontmatter:
      raise ValueError(f"Invalid registry frontmatter: {file.name}")
    entry = cast(dict[str, Any], yaml.load(frontmatter[1], Loader=RegistryLoader))
    slug = re.sub(r"\.mdx?\Z", "", file.name)
    body_path = f"registry/skills/{slug}/SKILL.md"
    exposed = entry.get("mcp_exposed", False)
    if not (root / body_path).exists():
      if exposed is True:
        raise ValueError(f"Missing skill body: {body_path}")
      continue
    if entry.get("kind") != "skill" or entry.get("slug") != slug:
      raise ValueError(f"Invalid community skill entry: {file.name}")
    if not isinstance(exposed, bool):
      raise ValueError(f"mcp_exposed must be boolean: {file.name}")
    reviewed_at = iso_date(entry["reviewedAt"]) if "reviewedAt" in entry else None
    if exposed and not reviewed_at:
      raise ValueError(f"MCP publication requires reviewedAt: {file.name}")
    body: str = parse(SkillBody, (root / body_path).read_bytes().decode("utf-8", "replace"))
    atoms.append(
      DiscoveredAtom(
        id=f"community/{slug}",
        tier="community",
        slug=slug,
        title=_text(entry.get("title"), "title", 120),
        description=_text(entry.get("description"), "description", 500),
        body=body,
        body_path=body_path,
        estimated_tokens=estimate_tokens(body),
        mcp_exposed=exposed and entry.get("status") == "live",
        reviewed_at=reviewed_at,
      )
    )
  return atoms
