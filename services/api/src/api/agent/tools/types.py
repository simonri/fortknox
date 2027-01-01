"""The tool contract the assistant dispatches against, without importing the MCP package (port of src/lib/agent/tools/types.ts):
core declares it, api.mcp registers tools that satisfy it."""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, NotRequired, TypedDict, TypeGuard
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True, slots=True)
class AgentActorContext:
  """Who a tool runs as; the assistant always passes `agent_chat` with the conversation id."""

  type: Literal["user", "api_key", "mcp_oauth", "cron", "agent_chat"]
  id: str | None = None
  label: str | None = None


@dataclass(frozen=True, slots=True)
class AgentToolAnnotations:
  """Hints for our own scoping and policy; the model never sees them. None: not stated."""

  read_only_hint: bool | None = None
  destructive_hint: bool | None = None
  idempotent_hint: bool | None = None
  open_world_hint: bool | None = None


type AgentToolExecute = Callable[[dict[str, Any], UUID, UUID, AsyncSession, AgentActorContext | None], Awaitable[Any]]


@dataclass(frozen=True, slots=True)
class AgentTool:
  name: str
  description: str
  input_schema: Mapping[str, Any]
  # (args, company_id, user_id, session, actor)
  execute: AgentToolExecute
  output_schema: Mapping[str, Any] | None = None
  annotations: AgentToolAnnotations | None = None
  # How a staging tool takes the agent's reason (AgentReasonArg of lib/pending-operations/agent-reason.ts): 'added' is split off
  # its arguments before execute runs, 'own' is its own argument, kept and copied.
  agent_reason: Literal["added", "own"] | None = None


class StagedPeriodStatus(TypedDict):
  period_id: NotRequired[str | None]
  status: Literal["open", "locked", "closed"]
  lock_date: NotRequired[str | None]


class StagedOperationResult(TypedDict):
  """The envelope a write tool answers with when its operation waits for approval."""

  staged: Literal[True]
  operation_id: NotRequired[str]
  # The proposal's number in its company ("Förslag 128").
  operation_number: NotRequired[int]
  risk_level: Literal["low", "medium", "high"]
  actor: dict[str, str]
  message: str
  preview: Any
  period_status: NotRequired[StagedPeriodStatus]
  next: NotRequired[Any]


def is_staged_operation(value: Any) -> TypeGuard[StagedOperationResult]:
  return isinstance(value, Mapping) and value.get("staged") is True and isinstance(value.get("risk_level"), str)
