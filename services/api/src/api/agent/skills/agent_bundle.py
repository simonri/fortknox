"""An agent and what it knows about the company (port of src/lib/agent-skills/agent-bundle.ts): the Agenter page's overview,
without bodies, and the bundle one agent starts with."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Literal, NotRequired, TypedDict
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.context.remembered_facts import RememberedFact, load_remembered_facts
from api.agent.skills.agents import AGENTS, CONNECTION_SETTINGS, OWN_AGENT_KNOWLEDGE, AgentConnection, CheckableConnection, is_agent_id, is_checkable
from api.agent.skills.areas import AREAS, Area, areas_of
from api.agent.skills.atoms import to_summary
from api.agent.skills.company_skills import load_company_skill_rows, own_skill
from api.agent.skills.registry import REGISTRY_SKILLS, RegistrySkillId, registry_skill_slug
from api.agent.skills.types import Skill
from api.agent.skills.workflows import AiClient, kvittojakten_skills, workflow_skills
from api.arkiv.map import ArkivMap, build_arkiv_map
from api.common.js_regex import js_re
from api.common.zod import js_length
from api.companies.attribution import creator_fields
from api.reconciliation import db

log = structlog.get_logger("agent-skills.bundle")

type ConnectionStatus = Literal["connected", "missing", "in_ai", "unknown"]
# `default`: the agent ships with it; `added`: the company chose it.
type KnowledgeSource = Literal["default", "added"]


class AgentConnectionState(TypedDict):
  kind: AgentConnection
  status: ConnectionStatus
  # Where to fix a missing connection.
  settings_href: NotRequired[str]


class Reference(TypedDict):
  id: str
  title: str


class CompanyAtom(Reference):
  tier: Literal["vertical", "modifier"]


class KnowledgeMeta(Reference):
  tier: str
  source: KnowledgeSource
  summary: str
  version: int | None
  reviewed_at: str | None


class Knowledge(KnowledgeMeta):
  body: str


class IndustrySectionMeta(Reference):
  """One section of an industry or company-form pack, with the pack it belongs to."""

  parent_id: str


class IndustrySection(IndustrySectionMeta):
  body: str


class OverviewWorkflow(TypedDict):
  slug: str
  version: int | None


class BundleWorkflow(OverviewWorkflow):
  body: str


class AgentOverview(TypedDict):
  id: RegistrySkillId
  workflow: OverviewWorkflow
  # How many of the company facts this agent reads are known for the company.
  facts_known: int
  knowledge: list[KnowledgeMeta]
  references: list[Reference]
  company: list[CompanyAtom]
  # The company's pack sections tagged with this agent's areas: inlined when it starts.
  industry_sections: list[IndustrySectionMeta]
  connections: list[AgentConnectionState]
  # Defaults the company took away, so the page can offer them back.
  removed: list[str]


class AgentsOverview(TypedDict):
  agents: list[AgentOverview]
  # Confirmed company facts the agent sees in its briefing.
  facts: int
  # Running agreements read from the company's documents.
  agreements: int
  # What agents remember about the company (remember_fact).
  remembered: int
  # Documents an agent can search and read.
  documents: int
  # What the company chose for its own agents, keyed by own/<id>.
  own_knowledge: dict[str, list[KnowledgeMeta]]
  # What an own agent the company has not adjusted carries.
  own_default: list[KnowledgeMeta]


class KnownFact(TypedDict):
  label: str
  value: str
  valid_from: str | None


class Remembered(TypedDict):
  fact_id: str
  text: str
  saved_at: str | None
  # Who saved it (never an e-mail), or that the person's account is gone.
  created_by: NotRequired[str]
  created_by_deleted: NotRequired[bool]


class KnownDocuments(TypedDict):
  total: int
  look_up: list[str]


class CompanyKnowledge(TypedDict):
  """What is known about the company, cut to what this agent acts on. Registry and ledger facts, the owner's documents
  (agreements) and what agents were told (remembered) arrive inline; the archive itself stays one lookup away."""

  name: str | None
  org_number: str | None
  facts: list[KnownFact]
  agreements: NotRequired[list[Any]]
  # All of it, newest first, so a later fact can settle an earlier one. fact_id goes into remember_fact's replaces.
  remembered: list[Remembered]
  documents: KnownDocuments


class BundleAgent(TypedDict):
  id: str
  name: str


class AgentBundle(TypedDict):
  agent: BundleAgent
  workflow: BundleWorkflow
  knowledge: list[Knowledge]
  # The company's industry and company-form sections tagged with this flow's areas, inlined after the knowledge within the same
  # budget. Empty for own agents.
  industry_sections: list[IndustrySection]
  references: list[Reference]
  company: list[CompanyAtom]
  company_knowledge: CompanyKnowledge
  connections: list[AgentConnectionState]


@dataclass
class KnowledgeChoice:
  """A company's changes to one agent's knowledge (company_agent_knowledge)."""

  added: list[str] = field(default_factory=list)
  removed: set[str] = field(default_factory=set)


@dataclass(frozen=True, slots=True)
class KnowledgeItem:
  id: str
  source: KnowledgeSource


_ATOM_META: Final = "id, tier, title, description, version, reviewed_at, parent_atom_id"
# A withdrawn or unexposed atom never reaches an agent (the kill switch).
_LIVE: Final = "is_active AND mcp_exposed"


def _workflow_for(id_: RegistrySkillId, client: AiClient) -> Skill:
  slug = registry_skill_slug(id_, client)
  return next(skill for skill in [*workflow_skills, *kvittojakten_skills] if skill["slug"] == slug)


def _reference(row: dict[str, Any]) -> Reference:
  return {"id": row["id"], "title": row["title"] if row["title"] is not None else row["id"]}


def _meta(row: dict[str, Any], source: KnowledgeSource) -> KnowledgeMeta:
  return {
    **_reference(row),
    "tier": row["tier"],
    "source": source,
    "summary": to_summary(row["description"], 160),
    "version": row["version"],
    "reviewed_at": row["reviewed_at"],
  }


async def _knowledge_choices(session: AsyncSession, company_id: UUID) -> dict[str, KnowledgeChoice]:
  """By agent. The company's own knowledge goes by `own/<id>`, as it does everywhere else."""
  rows = await db.rows(
    session,
    """
    SELECT agent_id, coalesce('own/' || own_skill_id, atom_id) AS knowledge_id, included
      FROM company_agent_knowledge WHERE company_id = :company_id ORDER BY created_at
    """,
    {"company_id": company_id},
  )
  choices: dict[str, KnowledgeChoice] = {}
  for row in rows:
    choice = choices.setdefault(row["agent_id"], KnowledgeChoice())
    if row["included"]:
      choice.added.append(row["knowledge_id"])
    else:
      choice.removed.add(row["knowledge_id"])
  return choices


def _pack_of(reference_id: str) -> str:
  """A reference travels with its pack: "horizontal/swedish-vat/x" belongs to "horizontal/swedish-vat"."""
  return "/".join(reference_id.split("/")[:2])


def effective_knowledge(defaults: Sequence[str], choice: KnowledgeChoice | None) -> list[KnowledgeItem]:
  """The knowledge an agent carries for this company: its defaults, minus what was taken away, plus what was added."""
  choice = choice or KnowledgeChoice()
  return [
    *(KnowledgeItem(id_, "default") for id_ in defaults if id_ not in choice.removed),
    *(KnowledgeItem(id_, "added") for id_ in choice.added if id_ not in defaults),
  ]


async def _atoms(session: AsyncSession, ids: Iterable[str], *, with_body: bool) -> dict[str, dict[str, Any]]:
  wanted = sorted(set(ids))
  if not wanted:
    return {}
  columns = f"{_ATOM_META}, body" if with_body else _ATOM_META
  rows = await db.rows(session, f"SELECT {columns} FROM agent_atom_registry WHERE id = ANY (:ids) AND {_LIVE}", {"ids": wanted})
  return {row["id"]: row for row in rows}


async def _own_knowledge(session: AsyncSession, company_id: UUID, ids: Iterable[str]) -> dict[str, dict[str, Any]]:
  """The company's own knowledge items among `ids`, shaped as registry rows so they list and inline like packs: only what a
  person added and has not withdrawn."""
  wanted = {id_ for id_ in ids if id_.startswith("own/")}
  if not wanted:
    return {}
  skills = [own_skill(row) for row in await load_company_skill_rows(session, company_id)]
  return {
    skill["slug"]: {
      "id": skill["slug"],
      "tier": "own",
      "title": skill["name"],
      "description": skill["summary"],
      "version": None,
      "reviewed_at": None,
      "parent_atom_id": None,
      "body": skill["body"],
    }
    for skill in skills
    if skill and skill.get("itemKind") == "rules" and skill["slug"] in wanted
  }


async def _profile_atoms(session: AsyncSession, company_id: UUID) -> list[str]:
  row = await db.one(session, "SELECT vertical_atoms, modifier_atoms FROM agent_profiles WHERE company_id = :c", {"c": company_id})
  return [*(row["vertical_atoms"] or []), *(row["modifier_atoms"] or [])] if row else []


async def _industry_sections(session: AsyncSession, pack_ids: list[str], areas: Sequence[Area], *, with_body: bool) -> list[dict[str, Any]]:
  """The sections of the company's live packs tagged with any of `areas`, in profile order. An untagged section never matches:
  it stays loadable on demand through the pack's own reference list."""
  if not pack_ids or not areas:
    return []
  columns = f"{_ATOM_META}, trigger_signals{', body' if with_body else ''}"
  rows = await db.rows(session, f"SELECT {columns} FROM agent_atom_registry WHERE parent_atom_id = ANY (:packs) AND {_LIVE} ORDER BY id", {"packs": pack_ids})
  tagged = [{**row, "areas": areas_of(row["trigger_signals"])} for row in rows]
  order = {id_: place for place, id_ in enumerate(pack_ids)}
  return sorted((row for row in tagged if any(area in areas for area in row["areas"])), key=lambda row: order[row["parent_atom_id"]])


def _section_meta(row: dict[str, Any]) -> IndustrySectionMeta:
  return {**_reference(row), "parent_id": row["parent_atom_id"]}


_FRONTMATTER: Final = js_re(r"^---\n(?:.|\r|\n|\u2028|\u2029)*?\n---\n+")


def _strip_frontmatter(body: str) -> str:
  """The frontmatter (areas, audience) routes the file; the agent reads the text below it."""
  return _FRONTMATTER.sub("", body, count=1)


async def _status(session: AsyncSession, sql: str, company_id: UUID) -> ConnectionStatus:
  found, error = await db.attempt(session, lambda: db.one(session, f"SELECT EXISTS ({sql}) AS connected", {"company_id": company_id}))
  if error or not found:
    return "unknown"
  return "connected" if found["connected"] else "missing"


async def _connection_states(session: AsyncSession, company_id: UUID) -> dict[CheckableConnection, ConnectionStatus]:
  """A failed read says "unknown", never "missing": the page must not tell a connected user to connect."""
  return {
    "bank": await _status(session, "SELECT 1 FROM bank_connections WHERE company_id = :company_id AND status = 'active'", company_id),
    "skatteverket": await _status(
      session, "SELECT 1 FROM skatteverket_tokens WHERE company_id = :company_id AND coalesce(status, 'active') = 'active'", company_id
    ),
    "peppol": await _status(session, "SELECT 1 FROM peppol_access WHERE company_id = :company_id AND status = 'enabled'", company_id),
  }


def _connections_for(id_: RegistrySkillId, states: dict[CheckableConnection, ConnectionStatus]) -> list[AgentConnectionState]:
  out: list[AgentConnectionState] = []
  for kind in AGENTS[id_].connections:
    if not is_checkable(kind):
      out.append({"kind": kind, "status": "in_ai"})
    elif states[kind] == "missing":
      out.append({"kind": kind, "status": "missing", "settings_href": CONNECTION_SETTINGS[kind]})
    else:
      out.append({"kind": kind, "status": states[kind]})
  return out


def _company_atoms(atoms: dict[str, dict[str, Any]], profile_ids: list[str]) -> list[CompanyAtom]:
  rows = (atoms.get(id_) for id_ in profile_ids)
  return [{**_reference(row), "tier": row["tier"]} for row in rows if row and row["tier"] in ("vertical", "modifier")]


async def _count(session: AsyncSession, sql: str, company_id: UUID) -> int:
  """0 when the read fails: the number is only shown."""
  row = await db.guarded(session, lambda: db.one(session, f"SELECT count(*) AS n FROM {sql}", {"company_id": company_id}), None)
  return row["n"] if row else 0


async def load_agents_overview(session: AsyncSession, company_id: UUID, client: AiClient = "claude") -> AgentsOverview:
  """Every curated agent with its knowledge, the company's own atoms and connection states. No bodies."""
  profile_ids = await _profile_atoms(session, company_id)
  choices = await _knowledge_choices(session, company_id)
  ids = {
    *(id_ for agent in AGENTS.values() for id_ in (*agent.knowledge, *agent.references)),
    *profile_ids,
    *(id_ for choice in choices.values() for id_ in choice.added),
  }
  atoms = {**await _atoms(session, ids, with_body=False), **await _own_knowledge(session, company_id, ids)}
  states = await _connection_states(session, company_id)
  facts = await db.guarded(
    session,
    lambda: db.rows(
      session,
      """
      SELECT DISTINCT predicate FROM company_facts
       WHERE company_id = :company_id AND subject_kind = 'company' AND sys_to IS NULL AND rank <> 'deprecated' AND status = 'confirmed'
      """,
      {"company_id": company_id},
    ),
    [],
  )
  known = {row["predicate"] for row in facts}
  agreements = await _count(session, "agreements WHERE company_id = :company_id AND status = 'active'", company_id)
  remembered = await _count(session, "agent_memory WHERE company_id = :company_id AND is_active", company_id)
  documents = await _count(session, "document_attachments WHERE company_id = :company_id AND admission_state = 'admitted'", company_id)
  company = _company_atoms(atoms, profile_ids)
  live_packs = {atom["id"] for atom in company}
  # Every tagged section once; each agent keeps those in its areas below.
  sections = [row for row in await _industry_sections(session, profile_ids, AREAS, with_body=False) if row["parent_atom_id"] in live_packs]

  def metas(items: list[KnowledgeItem]) -> list[KnowledgeMeta]:
    rows = ((atoms.get(item.id), item.source) for item in items)
    return [_meta(row, source) for row, source in rows if row and not row["parent_atom_id"]]

  def overview(id_: RegistrySkillId) -> AgentOverview:
    agent, choice, workflow = AGENTS[id_], choices.get(id_), _workflow_for(id_, client)
    knowledge = effective_knowledge(agent.knowledge, choice)
    packs = {item.id for item in knowledge}
    return {
      "id": id_,
      "workflow": {"slug": workflow["slug"], "version": workflow.get("version")},
      "facts_known": sum(fact in known for fact in agent.facts),
      "knowledge": metas(knowledge),
      "references": [_reference(atoms[r]) for r in agent.references if _pack_of(r) in packs and r in atoms],
      "company": company,
      "industry_sections": [_section_meta(row) for row in sections if any(area in agent.areas for area in row["areas"])],
      "connections": _connections_for(id_, states),
      "removed": [k for k in agent.knowledge if choice and k in choice.removed],
    }

  return {
    "own_knowledge": {id_: metas(effective_knowledge(OWN_AGENT_KNOWLEDGE, choice)) for id_, choice in choices.items() if id_.startswith("own/")},
    "own_default": metas(effective_knowledge(OWN_AGENT_KNOWLEDGE, None)),
    "facts": len(known),
    "agreements": agreements,
    "remembered": remembered,
    "documents": documents,
    "agents": [overview(id_) for id_ in REGISTRY_SKILLS],
  }


async def _arkiv_map(session: AsyncSession, company_id: UUID) -> ArkivMap | None:
  """Best-effort: an archive that cannot be read never blocks the agent."""
  try:
    async with session.begin_nested():
      return await build_arkiv_map(session, company_id)
  except Exception:
    return None


async def _remembered_facts(session: AsyncSession, company_id: UUID) -> list[RememberedFact]:
  """Every remembered fact that no newer one replaced, not a ranked few. Best-effort: the workflow starts without them, and the
  log says why."""
  try:
    return (await load_remembered_facts(session, company_id)).facts
  except Exception as error:
    log.warning("Remembered facts unavailable; the workflow starts without them", companyId=str(company_id), error=str(error))
    return []


async def _company_knowledge(session: AsyncSession, company_id: UUID, wanted: Sequence[str] | None, *, agreements: bool) -> CompanyKnowledge:
  """`wanted`: the facts the agent acts on, in its order. An own agent declares none (None) and gets every fact the map holds."""
  arkiv = await _arkiv_map(session, company_id)
  facts = arkiv["company_facts"] if arkiv else []
  if wanted is not None:
    facts = sorted((fact for fact in facts if fact["predicate"] in wanted), key=lambda fact: wanted.index(fact["predicate"]))
  # Dated and newest first: without dates two that disagree could not be told apart.
  remembered = sorted(await _remembered_facts(session, company_id), key=lambda fact: fact.saved_at or "", reverse=True)
  knowledge: CompanyKnowledge = {
    "name": arkiv["company"]["name"] if arkiv else None,
    "org_number": arkiv["company"]["org_number"] if arkiv else None,
    "facts": [{"label": fact["label"], "value": fact["value"], "valid_from": fact["valid_from"]} for fact in facts],
    "remembered": [{"fact_id": fact.fact_id, "text": fact.content, "saved_at": fact.saved_at, **creator_fields(fact.created_by)} for fact in remembered],
    "documents": {"total": arkiv["documents"]["total"] if arkiv else 0, "look_up": arkiv["how_to"] if arkiv else []},
  }
  if agreements:
    knowledge["agreements"] = list(arkiv["agreements"]) if arkiv else []
  return knowledge


# Knowledge bodies inlined per run, shared by the knowledge and then the company's industry sections; what does not fit is
# listed to load on demand. 30K keeps a whole bundle well under a client's tool-output cap (an 80 KB Bokför transaktioner bundle
# was diverted to a file in Claude Code), while every flow's default packs still fit with room for the industry sections.
INLINE_BUDGET: Final = 30_000


class _Budget:
  def __init__(self) -> None:
    self._used = 0

  def takes(self, body: str) -> bool:
    length = js_length(body)
    if self._used + length > INLINE_BUDGET:
      return False
    self._used += length
    return True


def _inlined_knowledge(rows: dict[str, dict[str, Any]], items: list[KnowledgeItem], budget: _Budget) -> tuple[list[Knowledge], list[Reference]]:
  inline: list[Knowledge] = []
  overflow: list[Reference] = []
  for item in items:
    row = rows.get(item.id)
    if not row or not row["body"] or row["parent_atom_id"]:
      continue
    body = _strip_frontmatter(row["body"])
    # A whole industry or company-form pack the company added by hand can be more than the rest of the bundle: the sections of
    # its own packs that concern the flow are inlined as industry_sections, the whole pack is listed to load on demand.
    added_pack = item.source == "added" and row["tier"] in ("vertical", "modifier")
    if not added_pack and budget.takes(body):
      inline.append({**_meta(row, item.source), "body": body})
    else:
      overflow.append(_reference(row))
  return inline, overflow


def _inlined_sections(rows: Iterable[dict[str, Any]], budget: _Budget) -> tuple[list[IndustrySection], list[Reference]]:
  """The sections that fit what the knowledge left of the budget; the rest become references."""
  inline: list[IndustrySection] = []
  overflow: list[Reference] = []
  for row in rows:
    body = _strip_frontmatter(row["body"] or "")
    if not body:
      continue
    if budget.takes(body):
      inline.append({**_section_meta(row), "body": body})
    else:
      overflow.append(_reference(row))
  return inline, overflow


async def _agent_workflow(session: AsyncSession, company_id: UUID, id_: str, client: AiClient) -> Skill | None:
  if is_agent_id(id_):
    return _workflow_for(id_, client)
  if not id_.startswith("own/"):
    return None
  row = next((row for row in await load_company_skill_rows(session, company_id) if f"own/{row['id']}" == id_), None)
  return own_skill(row) if row else None


async def load_agent_bundle(session: AsyncSession, company_id: UUID, id_: str, client: AiClient = "claude") -> AgentBundle | None:
  """One agent, ready to run: the instruction body, the knowledge the company gave it inlined within a budget, then the
  company's pack sections tagged with the flow's areas in what is left of it; references and company atoms are ids to load with
  load_skill. `own/<id>` runs a company's own agent the same way. None for an agent that does not exist."""
  workflow = await _agent_workflow(session, company_id, id_, client)
  if workflow is None:
    return None
  curated_id = id_ if is_agent_id(id_) else None
  agent = AGENTS[curated_id] if curated_id else None
  references = agent.references if agent else ()

  profile_ids = await _profile_atoms(session, company_id)
  items = effective_knowledge(agent.knowledge if agent else OWN_AGENT_KNOWLEDGE, (await _knowledge_choices(session, company_id)).get(id_))
  packs = [item.id for item in items]
  bodies = {**await _atoms(session, packs, with_body=True), **await _own_knowledge(session, company_id, packs)}
  atoms = await _atoms(session, [*references, *profile_ids], with_body=False)
  company = _company_atoms(atoms, profile_ids)
  live_packs = {atom["id"] for atom in company}
  # Own agents name no areas, so they get no sections.
  sections = await _industry_sections(session, profile_ids, agent.areas if agent else (), with_body=True)

  budget = _Budget()
  knowledge, left_out = _inlined_knowledge(bodies, items, budget)
  inlined, sections_left_out = _inlined_sections((row for row in sections if row["parent_atom_id"] in live_packs), budget)
  return {
    "agent": {"id": id_, "name": workflow["name"]},
    "workflow": {"slug": workflow["slug"], "version": workflow.get("version"), "body": workflow["body"]},
    "knowledge": knowledge,
    "industry_sections": inlined,
    "references": [*left_out, *sections_left_out, *(_reference(atoms[r]) for r in references if _pack_of(r) in packs and r in atoms)],
    "company": company,
    "company_knowledge": await _company_knowledge(session, company_id, agent.facts if agent else None, agreements=agent.agreements if agent else True),
    "connections": _connections_for(curated_id, await _connection_states(session, company_id)) if curated_id else [],
  }
