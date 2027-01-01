"""The public, MIT-licensed repository community instructions live in (ports of src/lib/agent-skills/community-repo.ts and
community-repo-name.ts): one folder per item under community/ with a SKILL.md. A reviewer reads every pull request; a merge
publishes, and an hourly sync (api.agent.skills.community_sync) brings merged items into every company's catalogue. This module
is the format both ways: an own item written out for review, and a file read back.
"""

import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any, Final, Literal, TypedDict, get_args

import yaml
from pydantic import ConfigDict, Field

from api.agent.skills.types import CommunityKind
from api.agent.skills.validation import SkillBody
from api.common.js_error import UNDEFINED, js_slice
from api.common.js_regex import js_re
from api.common.yaml_text import CORE_SCALARS, yaml_string
from api.common.zod import OMIT, ZodModel, ZString, js_trim, max_len, min_len, regex, safe_parse, uuid
from api.mailer.community_templates import encode_uri_component

COMMUNITY_REPO: Final = "erp-mafia/accounted-skills"
COMMUNITY_DIR: Final = "community"

# The public website, where every approved item has its own page.
COMMUNITY_SITE: Final = "https://www.accounted.se"

# The repository says "knowledge"; the app calls the same kind "rules".
type RepoKind = Literal["workflow", "knowledge", "analysis"]
_REPO_KIND: Final[dict[CommunityKind, RepoKind]] = {"workflow": "workflow", "rules": "knowledge", "analysis": "analysis"}
_ITEM_KIND: Final[dict[RepoKind, CommunityKind]] = {repo: kind for kind, repo in _REPO_KIND.items()}

# Industries a community item may name; the catalogue shows it under vertical/<id>.
type CommunityIndustry = Literal["konsult-it", "bygg-hantverk", "e-handel", "restaurang-cafe", "vard-halsa", "software-saas-ai", "reklambyra-marknadsforing"]
COMMUNITY_INDUSTRIES: Final[tuple[CommunityIndustry, ...]] = get_args(CommunityIndustry.__value__)


# ── Folder names ────────────────────────────────────────────────────────────────────────────────────────────────


def is_reserved_community_slug(slug: str) -> bool:
  """The shipped knowledge packs are named swedish-* in the same repository, and the website serves both at
  /instruktioner/<name>: a community folder with such a name would take over the pack's page there."""
  return slug.startswith("swedish-")


def community_slug(title: str) -> str:
  """A folder name from a title: lowercase ascii, digits and hyphens, never one of the shipped packs' names."""
  decomposed = unicodedata.normalize("NFKD", title.lower().replace("å", "a").replace("ä", "a").replace("ö", "o").replace("é", "e"))
  ascii_ = re.sub(r"[^a-z0-9]+", "-", re.sub("[\u0300-\u036f]", "", decomposed))
  slug = ascii_.strip("-")[:60].rstrip("-") or "instruktion"
  return f"community-{slug}"[:60].rstrip("-") if is_reserved_community_slug(slug) else slug


# ── Writing ─────────────────────────────────────────────────────────────────────────────────────────────────────

_OWN_WORDS: Final = re.compile(r"\n## (?:Så beskrev användaren det|How the user described it)\n[\s\S]*?(?=\n## |\s*\Z)")


def public_body(body: str) -> str:
  """What an own item's body keeps when it goes public: everything but the user's own words from the AI conversation, which were
  written for the company, not for others."""
  return js_trim(_OWN_WORDS.sub("", body, count=1)) + "\n"


# What a shared instruction touches, shown on its post image on the website.
type CommunityConnection = Literal["gmail", "mail", "bank", "skatteverket"]

_GMAIL: Final = js_re(r"gmail", "i")
_MAIL: Final = js_re(r"\b(e-?post|mejl\w*|mail\w*|inkorg\w*|outlook)\b", "i")
_BANK: Final = js_re(r"bank|kontoutdrag", "i")
_SKATTEVERKET: Final = js_re(r"skatteverket|skattekonto\w*|momsdeklaration\w*|arbetsgivardeklaration\w*|\bagi\b", "i")


def detect_connections(body: str) -> list[CommunityConnection]:
  """A first guess at what an instruction touches, from its words. It lands in the file the reviewer opens, where they correct
  it before the merge; a wrong guess only mislabels the picture, it changes no access."""
  found: list[CommunityConnection] = []
  if _GMAIL.search(body):
    found.append("gmail")
  elif _MAIL.search(body):
    found.append("mail")
  if _BANK.search(body):
    found.append("bank")
  if _SKATTEVERKET.search(body):
    found.append("skatteverket")
  return found


@dataclass(frozen=True, slots=True, kw_only=True)
class CommunitySubmission:
  slug: str
  title: str
  description: str
  kind: CommunityKind
  author: str
  body: str
  submission_id: str


def to_community_skill_md(s: CommunitySubmission) -> str:
  """The SKILL.md a reviewer opens as a pull request for a submission."""
  connections = detect_connections(f"{s.title}\n{s.description}\n{s.body}")
  lines = [
    f"name: {yaml_string(s.slug)}",
    f"description: {yaml_string(s.description)}",
    f"title: {yaml_string(s.title)}",
    f"kind: {_REPO_KIND[s.kind]}",
    f"author: {yaml_string(s.author)}",
    "industries: []",
    *(["connections:", *(f"  - {connection}" for connection in connections)] if connections else []),
    "language: sv",
    f"submission: {yaml_string(s.submission_id)}",
  ]
  return "---\n" + "\n".join(lines) + f"\n---\n\n{public_body(s.body)}"


# ── Reading ─────────────────────────────────────────────────────────────────────────────────────────────────────


class _CoreLoader(yaml.SafeLoader):
  """js-yaml's reading of a plain scalar: YAML 1.2's core types and dates, so `yes` and `on` are text; a key given twice is an
  error."""

  yaml_implicit_resolvers: dict[str, list[tuple[str, re.Pattern[str]]]] = {}

  def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
    keys = [key.value for key, _ in node.value if isinstance(key, yaml.ScalarNode)]
    if len(keys) != len(set(keys)):
      raise yaml.constructor.ConstructorError(None, None, "duplicated mapping key", node.start_mark)
    return super().construct_mapping(node, deep)


_PLAIN_VALUES: Final[dict[str, Any]] = {"null": None, "bool": True, "number": 0, "timestamp": datetime.min}
"""What a plain scalar that is not text becomes: the schema below only asks whether a value is text."""

for _kind, _pattern in CORE_SCALARS.items():
  _CoreLoader.add_implicit_resolver(f"!core-{_kind}", _pattern, None)
  _CoreLoader.add_constructor(f"!core-{_kind}", lambda _loader, _node, value=_PLAIN_VALUES[_kind]: value)


class _Frontmatter(ZodModel):
  model_config = ConfigDict(extra="ignore")

  name: ZString
  description: Annotated[ZString, min_len(1), max_len(1024)]
  title: Annotated[ZString, min_len(1), max_len(120)] = OMIT
  kind: RepoKind
  author: Annotated[ZString, regex(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}$")]
  industries: list[CommunityIndustry] = Field(default_factory=list)
  language: Literal["sv", "en"] = "sv"
  submission: Annotated[ZString, uuid()] = OMIT


@dataclass(frozen=True, slots=True, kw_only=True)
class ParsedCommunitySkill:
  slug: str
  title: str
  description: str
  kind: CommunityKind
  author: str
  industries: list[str]
  submission_id: str | None
  # The whole file, frontmatter included: what the AI reads, as for the shipped skills.
  body: str


class BrokenCommunitySkill(Exception):
  """A file that cannot be read; the message names what to fix."""


_SLUG: Final = js_re(r"^[a-z0-9][a-z0-9-]{0,99}$")
_FILE: Final = re.compile(r"---\r?\n([\s\S]*?)\r?\n---\r?\n?([\s\S]*)\Z")
_HEADING: Final = js_re(r"(?:^|(?<=[\n\r\u2028\u2029]))#\s+(.+)")


def parse_community_skill_md(slug: str, text: str) -> ParsedCommunitySkill:
  """Reads one community/<slug>/SKILL.md. Raises BrokenCommunitySkill."""
  if not _SLUG.search(slug):
    raise BrokenCommunitySkill("folder name: lowercase letters, digits and hyphens")
  if is_reserved_community_slug(slug):
    raise BrokenCommunitySkill("folder name: swedish-* is reserved for Accounted's own knowledge")
  match = _FILE.match(text)
  if not match:
    raise BrokenCommunitySkill("missing frontmatter")
  try:
    # An empty document has no value at all in js-yaml.
    raw = yaml.load(match[1], Loader=_CoreLoader) if yaml.compose(match[1], Loader=_CoreLoader) else UNDEFINED
  except (yaml.YAMLError, ValueError, TypeError) as error:
    raise BrokenCommunitySkill("frontmatter is not valid YAML") from error
  parsed = safe_parse(_Frontmatter, raw)
  if parsed.error or parsed.data is None:
    issues = parsed.error.issues if parsed.error else []
    raise BrokenCommunitySkill(f"frontmatter: {', '.join('.'.join(map(str, issue.path)) or issue.message for issue in issues)}")
  front: _Frontmatter = parsed.data
  if front.name != slug:
    raise BrokenCommunitySkill("name must match the folder name")
  body = safe_parse(SkillBody, text)
  if body.error or body.data is None:
    raise BrokenCommunitySkill(f"body: {' '.join(issue.message for issue in body.error.issues) if body.error else ''}")
  heading = _HEADING.search(match[2])
  title = front.title if front.title is not None else js_trim(heading[1]) if heading else slug
  return ParsedCommunitySkill(
    slug=slug,
    title=js_slice(title, 120),
    description=js_slice(front.description, 500),
    kind=_ITEM_KIND[front.kind],
    author=front.author.lower(),
    industries=list(front.industries),
    submission_id=front.submission,
    body=body.data,
  )


# ── Privacy ─────────────────────────────────────────────────────────────────────────────────────────────────────


class PrivacyFinding(TypedDict):
  kind: Literal["personnummer", "orgnummer", "bank", "email", "phone"]
  sample: str


_PRIVATE: Final[tuple[tuple[Literal["personnummer", "orgnummer", "bank", "email", "phone"], re.Pattern[str]], ...]] = (
  ("personnummer", js_re(r"\b(19|20)?\d{2}(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])[-+]?\d{4}\b")),
  ("orgnummer", js_re(r"\b[1-9]\d{5}-\d{4}\b")),
  ("bank", js_re(r"\bSE\d{2}(?:\s?\d{4}){5}\b|\b\d{3,4}-\d{4}\b(?=[^\d]*(bankgiro|bg))", "i")),
  ("email", js_re(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")),
  ("phone", js_re(r"(?:\+46|\b0)7\d[\s-]?\d{3}[\s-]?\d{2}[\s-]?\d{2}\b")),
)


def privacy_findings(text: str) -> list[PrivacyFinding]:
  """A first screen for what must never be published: identity numbers, account numbers, e-mail addresses and phone numbers. It
  flags for the reviewer, who decides; it does not replace reading the text. One finding per distinct hit: an organisation
  number and a personnummer overlap on the same digits."""
  found: dict[str, PrivacyFinding] = {}
  for kind, pattern in _PRIVATE:
    for match in pattern.finditer(text):
      found.setdefault(match[0], {"kind": kind, "sample": match[0]})
  return list(found.values())


# ── Addresses ───────────────────────────────────────────────────────────────────────────────────────────────────

# GitHub keeps a prefilled new-file URL working up to roughly this length.
_MAX_URL: Final = 7500


def github_new_file_url(slug: str, content: str) -> str | None:
  """Opens GitHub's editor with the file filled in, as the reviewer: GitHub then offers to commit it to a new branch and open a
  pull request. None when the file is too long for a URL; the reviewer copies it instead."""
  filename = encode_uri_component(f"{COMMUNITY_DIR}/{slug}/SKILL.md")
  url = f"https://github.com/{COMMUNITY_REPO}/new/main?filename={filename}&value={encode_uri_component(content)}"
  return url if len(url) <= _MAX_URL else None


def community_repo_url(slug: str) -> str:
  """Where a published item lives in the repository."""
  return f"https://github.com/{COMMUNITY_REPO}/tree/main/{COMMUNITY_DIR}/{slug}"


def community_page_url(slug: str) -> str:
  """A published item's page on the website."""
  return f"{COMMUNITY_SITE}/instruktioner/{slug}"
