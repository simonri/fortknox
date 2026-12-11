"""Who did something, in words (src/lib/attribution: format-actor.ts, person-names.ts, acting-byra.ts).

format-actor: the agent and the person it acted for ("Claude åt Jonas Ek"), never the credential it came through
("API-nyckel: MCP-klient (OAuth)"). Formatting only: every input is already stored on the row (actor_type and
actor_label on journal_entries, pending_operations and audit_log, and the user id the caller resolves to a name).
The words come from the caller; the Swedish-only legal surfaces use SV_ATTRIBUTION_WORDS. Words are given in their
sentence-medial form ("assistenten"); a standalone phrase gets its first letter raised, an inline one keeps it.

person-names: the names attribution lines give the people agents act for, read best-effort from `profiles`.

acting-byra: the byrå a user acts through for a company.
"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.models.auth import Profile
from api.models.tenancy import Team, TeamMember

# ── format-actor.ts ──────────────────────────────────────────────────────────────────────────────────────────

RESERVED_OAUTH_KEY_NAME = "MCP-klient (OAuth)"
"""The reserved name of every key the MCP OAuth token route mints (OAUTH_MCP_KEY_NAME, api.api_keys.service),
repeated here and pinned by the test. It names no client: the connection reads as a neutral "AI-anslutning"."""

_CONNECTOR_SUFFIX = js_re(r"\s+\((?:Anthropic|OpenAI|xAI|Microsoft|registered client)\)$")

_MCP_CLIENT_NAMES: tuple[tuple[Any, str], ...] = (
  (js_re(r"^claude[-_]?code"), "Claude Code"),
  (js_re(r"^claude"), "Claude"),
  (js_re(r"^chatgpt"), "ChatGPT"),
  (js_re(r"^codex"), "Codex"),
  (js_re(r"^cursor"), "Cursor"),
  (js_re(r"^gem[ie]ni"), "Gemini"),
  (js_re(r"^grok"), "Grok"),
  (js_re(r"^openclaw"), "OpenClaw"),
  (js_re(r"^opencode"), "OpenCode"),
  (js_re(r"^accounted-cli"), "Accounted CLI"),
  (js_re(r"^vscode"), "VS Code"),
  (js_re(r"^zed"), "Zed"),
)


def mcp_client_display_name(client: str | None) -> str | None:
  """The product name for an MCP client label ("claude-connector" is Claude), or None when it names no known
  product. The label is a marker a customer may set freely, so only a known product is shown."""
  label = js_trim(client).lower() if client is not None else None
  if not label:
    return None
  for pattern, name in _MCP_CLIENT_NAMES:
    if pattern.search(label):
      return name
  return None


@dataclass(frozen=True)
class AttributionWords:
  acted_for: Callable[[str, str], str]
  """"{agent} åt {person}"."""
  ai_connection: str
  assistant: str
  scheduled_run: str
  system: str
  service_account: Callable[[str], str]
  """"tjänstekontot {name}"."""
  service_account_plain: str
  api_key_plain: str
  unknown_person: str


SV_ATTRIBUTION_WORDS = AttributionWords(
  acted_for=lambda agent, person: f"{agent} åt {person}",
  ai_connection="AI-anslutning",
  assistant="assistenten",
  scheduled_run="schemalagd körning",
  system="systemet",
  service_account=lambda name: f"tjänstekontot {name}",
  service_account_plain="ett tjänstekonto",
  api_key_plain="en API-nyckel",
  unknown_person="en användare",
)


def attribution_words_from(t: Callable[..., str]) -> AttributionWords:
  """The words from the `attribution` message namespace: `t(key, values)`."""
  return AttributionWords(
    acted_for=lambda agent, person: t("acted_for", {"agent": agent, "person": person}),
    ai_connection=t("ai_connection"),
    assistant=t("assistant"),
    scheduled_run=t("scheduled_run"),
    system=t("system"),
    service_account=lambda name: t("service_account", {"name": name}),
    service_account_plain=t("service_account_plain"),
    api_key_plain=t("api_key_plain"),
    unknown_person=t("person_unknown"),
  )


def _text(value: str | None) -> str | None:
  trimmed = js_trim(value) if value is not None else None
  return trimmed or None


def _upper_first(value: str) -> str:
  return value[0].upper() + value[1:] if value else value


def _agent_name(actor_type: str | None, actor_label: str | None, words: AttributionWords) -> tuple[str, bool]:
  """The agent's name or the generic word for it, and whether it is a generic word."""
  label = _text(actor_label)
  match actor_type:
    case "api_key" | "mcp_oauth":
      if not label:
        return (words.ai_connection, True) if actor_type == "mcp_oauth" else (words.api_key_plain, True)
      if label == RESERVED_OAUTH_KEY_NAME:
        return words.ai_connection, True
      return _CONNECTOR_SUFFIX.sub("", label, count=1) or label, False
    case "service_account":
      return (label, False) if label else (words.service_account_plain, True)
    case "agent_chat":
      return words.assistant, True
    case "cron":
      return words.scheduled_run, True
    case "system":
      return words.system, True
    case _:
      return (label, False) if label else (words.unknown_person, True)


def agent_display_name(actor_type: str | None, actor_label: str | None, words: AttributionWords = SV_ATTRIBUTION_WORDS, *, inline: bool = False) -> str:
  """The agent's own name, without the credential wording: "Claude (Anthropic)" is Claude, the reserved OAuth key an
  AI-anslutning, a manual key or a service account its name, agent_chat the assistant, cron a scheduled run, system
  the system, a person the person's label."""
  name, generic = _agent_name(actor_type, actor_label, words)
  return _upper_first(name) if generic and not inline else name


def format_actor_attribution(
  actor_type: str | None,
  actor_label: str | None = None,
  person_name: str | None = None,
  words: AttributionWords = SV_ATTRIBUTION_WORDS,
  *,
  inline: bool = False,
) -> str:
  """Who did something: "Claude åt Jonas Ek", "Tjänstekontot Lager åt Jonas Ek", "Assistenten åt Jonas Ek"; just
  the agent when the person is unknown. A scheduled run and the system act for no one. A person is the person."""
  person = _text(person_name)

  def finish(value: str, generic: bool) -> str:
    return _upper_first(value) if generic and not inline else value

  match actor_type:
    case "cron" | "system":
      name, _ = _agent_name(actor_type, None, words)
      return finish(name, True)
    case "api_key" | "mcp_oauth" | "agent_chat" | "service_account":
      label = _text(actor_label)
      if actor_type == "service_account" and label:
        agent, generic = words.service_account(label), True
      else:
        agent, generic = _agent_name(actor_type, label, words)
      return finish(words.acted_for(agent, person) if person else agent, generic)
    case _:
      if person:
        return person
      name, generic = _agent_name("user", actor_label, words)
      return finish(name, generic)


# ── person-names.ts ──────────────────────────────────────────────────────────────────────────────────────────

_ID_CHUNK = 100
"""Ids per profiles read (the TS's gateway request-line bound, kept so the reads batch alike)."""


def _distinct_ids(user_ids: Iterable[str | UUID | None]) -> list[str]:
  seen: dict[str, None] = {}
  for user_id in user_ids:
    if user_id is not None and str(user_id):
      seen.setdefault(str(user_id), None)
  return list(seen)


async def resolve_person_names(session: AsyncSession, user_ids: Iterable[str | UUID | None]) -> dict[str, str]:
  """The names attribution lines give the people agents act for: the full name when they gave one, else the e-mail.
  Best-effort: a failed read leaves names out (the line then names the agent alone), never fails the caller."""
  names: dict[str, str] = {}
  ids = _distinct_ids(user_ids)
  for i in range(0, len(ids), _ID_CHUNK):
    try:
      async with session.begin_nested():
        rows = (
          await session.execute(select(Profile.id, Profile.email, Profile.full_name).where(Profile.id.in_([UUID(x) for x in ids[i : i + _ID_CHUNK]])))
        ).all()
    except Exception:  # best-effort, see the docstring
      continue
    for row in rows:
      name = _text(row.full_name) or _text(row.email)
      if name:
        names[str(row.id)] = name
  return names


@dataclass(frozen=True)
class Creator:
  """Who saved something, for surfaces that show the person by name and never by e-mail."""

  name: str | None
  """The full name; None when the person gave none, the account was deleted, or the profile could not be read."""
  deleted: bool
  """The account was deleted (the profiles tombstone). A profile that could not be read is not deleted."""


UNNAMED_CREATOR = Creator(name=None, deleted=False)


async def resolve_creators(session: AsyncSession, user_ids: Iterable[str | UUID | None]) -> dict[str, Creator]:
  """Creators by user id, for surfaces that must never show an e-mail: the e-mail is not even read. A deleted account
  keeps its profiles row as a tombstone (deleted_at, anonymized_at), so "deleted" is that positive signal only; a
  missing row or a failed read is left out, and creator_of reads it as UNNAMED_CREATOR."""
  creators: dict[str, Creator] = {}
  ids = _distinct_ids(user_ids)
  for i in range(0, len(ids), _ID_CHUNK):
    try:
      async with session.begin_nested():
        rows = (
          await session.execute(
            select(Profile.id, Profile.full_name, Profile.deleted_at, Profile.anonymized_at).where(Profile.id.in_([UUID(x) for x in ids[i : i + _ID_CHUNK]]))
          )
        ).all()
    except Exception:  # best-effort, see resolve_person_names
      continue
    for row in rows:
      deleted = row.deleted_at is not None or row.anonymized_at is not None
      creators[str(row.id)] = Creator(name=None if deleted else _text(row.full_name), deleted=deleted)
  return creators


def creator_of(creators: Mapping[str, Creator], user_id: str | UUID | None) -> Creator | None:
  """The creator of a row: None when the row records none, UNNAMED_CREATOR when the profile was not read."""
  if not user_id:
    return None
  return creators.get(str(user_id), UNNAMED_CREATOR)


class CreatorFields(TypedDict, total=False):
  created_by: str
  created_by_deleted: bool


def creator_fields(creator: Creator | None) -> CreatorFields:
  """The creator in an agent payload (MCP): `created_by` with the name, or `created_by_deleted` when the account was
  deleted; nothing when neither is known, so a payload never carries an e-mail or a placeholder label."""
  if creator is not None and creator.name:
    return {"created_by": creator.name}
  if creator is not None and creator.deleted:
    return {"created_by_deleted": True}
  return {}


# ── acting-byra.ts ───────────────────────────────────────────────────────────────────────────────────────────


async def acting_byra_name(session: AsyncSession, team_id: str | UUID | None, user_id: str | UUID) -> str | None:
  """The byrå a user acts through for a company: the name of the company's team when that team is a byrå
  (teams.kind = 'byra') and the user is a member of it, else None. A personal team ("Personal") never counts."""
  if not team_id:
    return None
  row = (
    await session.execute(
      select(Team.name, Team.kind)
      .join(TeamMember, TeamMember.team_id == Team.id)
      .where(TeamMember.team_id == UUID(str(team_id)), TeamMember.user_id == UUID(str(user_id)))
      .limit(1)
    )
  ).one_or_none()
  if row is None or row.kind != "byra":
    return None
  return _text(row.name)
