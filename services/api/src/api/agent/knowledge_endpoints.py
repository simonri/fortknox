"""What the company's agents know (ports of src/app/api/agent/{skills,knowledge}, agents/** and ai/connections):

GET   /agent/skills               the atoms the assistant ships with, each flagged active for the company; ?slug= answers one body
GET   /agent/knowledge            the exact ledger context the agent reads before booking, and its competence
GET   /agents                     the Agenter page: every agent's knowledge, the company's own atoms and connection states
GET   /agents/knowledge           the packs a company can give its agents, and its own knowledge
PATCH /agents/knowledge           add a pack to an agent, take one away, or reset the agent to its defaults
POST  /agents/community/feedback  an upvote on a community item, one per person
GET   /ai/connections             the person's connected AI clients
"""

from typing import Annotated, Any, Literal

from fastapi import Request
from pydantic import ConfigDict, Field
from starlette.responses import JSONResponse, Response

from api.agent import repository
from api.agent.context import agent_competence, ledger_context, ledger_deep
from api.agent.router import router
from api.agent.skills import agent_bundle, knowledge_choices
from api.agent.skills.community import CommunityFeedbackSchema, record_community_feedback
from api.common.http import PRIVATE_NO_STORE_HEADERS
from api.common.js_json import to_js_value
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import OMIT, ZodModel, ZString, max_len, min_len, regex
from api.companies.context import get_company_display_name
from api.onboarding import hem_inputs

_AGENT_ID = r"^(own\/[0-9a-f-]{36}|[a-z0-9][a-z0-9-]{0,63})$"


def _not_found(code: str, message: str, message_en: str) -> JSONResponse:
  return JSONResponse({"error": {"code": code, "message": message, "message_en": message_en}}, status_code=404)


class SkillsQuery(ZodModel):
  slug: Annotated[ZString, min_len(1)] = OMIT


@router.get("/agent/skills", summary="The assistant's domain knowledge", response_model=None)
@with_route_context("agent.skills.list")
async def list_skills(request: Request, ctx: RouteContext) -> Response:
  """Horizontal atoms are regulatory and always active; a vertical or modifier atom is active when the composer chose it for
  the company, and is shown dormant otherwise. Bodies are left out of the list."""
  try:
    query = validate_query(request.query_params, SkillsQuery, log=ctx.log, operation="agent.skills.list")
  except ValidationFailed as failed:
    return failed.response
  if query.slug:
    skill = await repository.skill(ctx.session, query.slug)
    if skill is None:
      return _not_found("SKILL_NOT_FOUND", "Kunskapen hittades inte.", "Skill not found.")
    return JSONResponse({"data": {**skill, "body": skill["body"] or ""}})
  chosen = await repository.profile_atoms(ctx.session, ctx.company_id)
  skills = await repository.list_skills(ctx.session)
  return JSONResponse({"data": [{**skill, "active": skill["tier"] == "horizontal" or skill["id"] in chosen} for skill in skills]})


@router.get("/agent/knowledge", summary="What the agent knows about the company", response_model=None)
@with_route_context("agent.knowledge.get")
async def get_knowledge(ctx: RouteContext) -> Response:
  """Derived per request from live bookings and never cached, so a fixed profile cannot go stale."""
  data = {
    "context": await ledger_context.build_ledger_context(ctx.session, ctx.company_id),
    "deep": await ledger_deep.build_deep_entities(ctx.session, ctx.company_id),
    "competence": await agent_competence.build_agent_competence(ctx.session, ctx.company_id),
    "companyName": await get_company_display_name(ctx.session, ctx.company_id) or "",
  }
  return JSONResponse({"data": to_js_value(data)})


class AgentsQuery(ZodModel):
  model_config = ConfigDict(extra="forbid")

  client: Literal["claude", "chatgpt", "grok"] = OMIT


@router.get("/agents", summary="The company's agents", response_model=None)
@with_route_context("agents.list")
async def list_agents(request: Request, ctx: RouteContext) -> Response:
  try:
    query = validate_query(request.query_params, AgentsQuery)
  except ValidationFailed as failed:
    return failed.response
  agents = await agent_bundle.load_agents_overview(ctx.session, ctx.company_id, query.client or "claude")
  return JSONResponse({"data": to_js_value(agents)}, headers=PRIVATE_NO_STORE_HEADERS)


@router.get("/agents/knowledge", summary="What the company can give its agents to know", response_model=None)
@with_route_context("agents.knowledge.list")
async def list_knowledge_options(ctx: RouteContext) -> Response:
  options: list[Any] = await knowledge_choices.load_knowledge_options(ctx.session, ctx.company_id)
  return JSONResponse({"data": to_js_value(options)}, headers=PRIVATE_NO_STORE_HEADERS)


class PackChoice(ZodModel):
  model_config = ConfigDict(extra="forbid")

  action: Literal["add", "remove"]
  agent_id: Annotated[ZString, regex(_AGENT_ID)]
  atom_id: Annotated[ZString, min_len(1), max_len(250)]


class ResetChoice(ZodModel):
  model_config = ConfigDict(extra="forbid")

  action: Literal["reset"]
  agent_id: Annotated[ZString, regex(_AGENT_ID)]


type KnowledgeChoice = Annotated[PackChoice | ResetChoice, Field(discriminator="action")]


@router.patch("/agents/knowledge", summary="Change what an agent knows", response_model=None)
@with_route_context("agents.knowledge.update", require_write=True)
async def update_knowledge(request: Request, ctx: RouteContext) -> Response:
  try:
    choice: PackChoice | ResetChoice = await validate_body(request, KnowledgeChoice)
  except ValidationFailed as failed:
    return failed.response
  defaults = await knowledge_choices.agent_defaults(ctx.session, ctx.company_id, choice.agent_id)
  if defaults is None:
    return _not_found("NOT_FOUND", "Agenten hittades inte.", "Agent not found.")
  atom_id = choice.atom_id if isinstance(choice, PackChoice) else None
  if choice.action == "add":
    options = await knowledge_choices.load_knowledge_options(ctx.session, ctx.company_id)
    if not any(option["id"] == atom_id for option in options):
      return _not_found("NOT_FOUND", "Kunskapen finns inte eller är inte tillgänglig.", "Knowledge not found or unavailable.")
  await knowledge_choices.apply_knowledge_choice(ctx.session, ctx.company_id, choice.agent_id, defaults, choice.action, atom_id)
  return JSONResponse({"data": {"agent_id": choice.agent_id}})


@router.post("/agents/community/feedback", summary="Upvote a community item", response_model=None)
@with_route_context("agents.community.feedback")
async def community_feedback(request: Request, ctx: RouteContext) -> Response:
  """`vote` false takes the vote back. Open to every member, viewers included: it changes nothing in the company's books."""
  try:
    body = await validate_body(request, CommunityFeedbackSchema)
  except ValidationFailed as failed:
    return failed.response
  saved = await record_community_feedback(ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, slug=body.slug, vote=body.vote)
  if saved is None:
    return _not_found("NOT_FOUND", "Community-instruktionen hittades inte.", "Community item not found.")
  return JSONResponse({"data": {"slug": body.slug, **saved}})


@router.get("/ai/connections", summary="The person's connected AI clients", response_model=None)
@with_route_context("ai.connections.list")
async def list_ai_connections(ctx: RouteContext) -> Response:
  """`data` is the verified clients work can be handed to. `agentConnected` also counts a live key that names no client."""
  connection = await hem_inputs.load_ai_connection(ctx.session, ctx.user.id)
  return JSONResponse({"data": connection["clients"], "agentConnected": connection["connected"]}, headers=PRIVATE_NO_STORE_HEADERS)
