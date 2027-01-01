"""What a company's own instruction may contain, and the bodies the Skills page sends (port of
src/lib/agent-skills/validation.ts)."""

from typing import Annotated, Literal

from pydantic import AfterValidator, ConfigDict, Field

from api.agent.skills.community import CommunityKind
from api.common.js_regex import js_re
from api.common.zod import OMIT, RefineCtx, ZodModel, ZString, ZTrue, js_trim, max_len, min_len, refine, regex, trim

_FENCE = js_re(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_INLINE_CODE = js_re(r"(`+)(.*?)\1")
_MODULE_LINE = js_re(r"^\s*(import|export)\s")
_EXECUTABLE = js_re(r"<\/?[A-Za-z]|[{}]|javascript\s*:", "i")

MAX_BODY_BYTES = 32_768


def markdown_problems(body: str) -> list[str]:
  """Shared by private skill saves and community validation. Not a trust check."""
  problems: list[str] = []
  fence: tuple[str, int] | None = None
  for number, line in enumerate(body.split("\n"), start=1):
    marker = _FENCE.search(line)
    if marker:
      character, length = marker[1][0], len(marker[1])
      if fence is None:
        fence = (character, length)
      elif character == fence[0] and length >= fence[1] and not js_trim(marker[2]):
        fence = None
      continue
    if fence:
      continue
    text = _INLINE_CODE.sub("", line)
    if _MODULE_LINE.search(text) or _EXECUTABLE.search(text):
      problems.append(f"Line {number}: use plain Markdown; tags, expressions, imports and executable URLs are not allowed.")
  if fence:
    problems.append("Unclosed fenced code block.")
  return problems


def _check_body(body: str) -> str:
  ctx = RefineCtx()
  if len(body.encode("utf-8", "surrogatepass")) > MAX_BODY_BYTES:
    ctx.add("Skill bodies may not exceed 32 KB.")
  for message in markdown_problems(body):
    ctx.add(message)
  ctx.done()
  return body


type SkillBody = Annotated[ZString, trim(), min_len(1), AfterValidator(_check_body)]

# A public author handle: lowercase letters, digits and hyphens, as shown after @ on the website.
AUTHOR_HANDLE = r"^[a-z0-9][a-z0-9-]{0,38}$"

# Handles nobody may publish under: they read as the product itself or as its staff. A handle is only a display name (authors
# are not verified by it), so these names must not be takeable at all.
RESERVED_HANDLES = frozenset(
  {
    "fortknox", "accounted", "gnubok", "admin", "administrator", "support", "help", "hjalp", "kundtjanst",
    "official", "staff", "team", "moderator", "granskare", "reviewer", "system", "root",
    "skatteverket", "bolagsverket", "anthropic", "claude", "openai", "chatgpt", "grok", "xai",
  }
)  # fmt: skip
_OWN_NAME = js_re(r"^(fortknox|accounted|gnubok)(-|$)")


def is_reserved_handle(handle: str) -> bool:
  """An exact reserved name, or one that starts with the product's own names (fortknox-team)."""
  name = handle.lower()
  return name in RESERVED_HANDLES or _OWN_NAME.search(name) is not None


class _Strict(ZodModel):
  model_config = ConfigDict(extra="forbid")


type _Name = Annotated[ZString, trim(), min_len(1), max_len(120)]
type _Description = Annotated[ZString, trim(), min_len(1), max_len(500)]


class CatalogSkillBody(_Strict):
  kind: Literal["catalog"]
  atom_id: Annotated[ZString, min_len(1), max_len(200)]
  scope: Literal["company", "team"] = "company"


class OwnSkillBody(_Strict):
  kind: Literal["own"]
  name: _Name
  description: _Description
  body: SkillBody
  scope: Literal["company", "team"] = "company"
  item_kind: CommunityKind = "workflow"


type CreateCompanySkill = Annotated[CatalogSkillBody | OwnSkillBody, Field(discriminator="kind")]


class EditSkill(_Strict):
  action: Literal["edit"]
  name: _Name
  description: _Description
  body: SkillBody


class SubmitSkill(_Strict):
  action: Literal["submit"]
  confirmed_no_customer_data: ZTrue
  author_handle: Annotated[ZString, regex(AUTHOR_HANDLE), refine(lambda handle: not is_reserved_handle(handle), "This handle is reserved.")]
  kind: CommunityKind = OMIT


class WithdrawSkill(_Strict):
  action: Literal["withdraw"]


class AddSkill(_Strict):
  action: Literal["add"]


type UpdateCompanySkill = Annotated[EditSkill | SubmitSkill | WithdrawSkill | AddSkill, Field(discriminator="action")]
type SkillChange = EditSkill | SubmitSkill | WithdrawSkill | AddSkill
