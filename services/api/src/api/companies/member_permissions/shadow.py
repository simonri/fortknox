"""Permission shadow mode: decide() (decide.py) runs next to today's permission checks at every door and changes
nothing. Where its answer disagrees with what today's code actually did, one row goes to permission_shadow_log; that
log, read over a week, is what enforcement waits for (port of src/lib/permissions/shadow.ts).

Guarantees, for every door that calls in:
  - the response is never touched: a door hands over what it did (allow, stage, or deny with a code) and goes on;
  - nothing raises into a request: every step is wrapped and a failure only logs a warning;
  - no database read at all, and no write on the way to the response: the comparison is in memory over what the door
    already knows, and a disagreement's row is written after the response. Where the TS used next/server's after(),
    Fortknox enqueues the `permissions.shadow_insert` actor on the request's (or actor's) JobQueueManager, which runs
    once the request has answered (the pattern of the webhook dispatch kick), or writes it in process when the request
    or run raises and its queued jobs are dropped (after() ran on a 500 too); outside one (scripts, tests) the write
    runs as an in-process task, as the TS's queueMicrotask fallback did;
  - one row per door, principal, company, reason and today's outcome per window (DEDUPE_WINDOW_MS, in process), so a
    systematic mismatch cannot write a row per request;
  - FORTKNOX_PERMISSIONS_SHADOW=off switches all of it off.

Not compared: a cookie-session read (the session door catalog classifies writes only), a refusal that is not about
permissions (package off, the paywall, a test key), approvals, which are decided per staged operation at the commit
seam, a request whose door did not read the role, and a missing scope (scope checks stay at the wire; decide() runs
behind them).

Each row says whether the difference is expected, with why:
  AGENT_NEVER_HOLDS   decide() refuses an agent members, settings and agents.autonomy by design (catalog.py);
  HANDLER_CHECK       the gate let the request through and the handler refused it (a check finer than a permission,
                      such as a colleague's key or the owner-only reset), which stays beside decide();
  a preset exception  a documented difference between a role's preset and today's route gate (preset_exceptions.py).
Everything else is unexpected (expected = False) and counts.
"""

import asyncio
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Literal

from api.common.logger import create_logger
from api.common.structured_errors import get_error_entry
from api.companies.member_permissions import shadow_writer
from api.companies.member_permissions.catalog import PERMISSION_CATALOG, PERMISSIONS, Permission
from api.companies.member_permissions.decide import AgentPrincipal, DecideInput, Decision, MandateLevel, PersonPrincipal, Principal, decide
from api.companies.member_permissions.doors import DoorClass, DoorRule, is_outside_door, session_request_door
from api.companies.member_permissions.mandate import AgentKeyKind, MandateKey, derive_mandate
from api.companies.member_permissions.preset_exceptions import preset_exception_for
from api.companies.member_permissions.presets import effective_person_permissions
from api.companies.member_permissions.shadow_writer import SHADOW_INSERT_ACTOR, ShadowRow
from api.settings import settings

log = create_logger("permissions/shadow")

DEDUPE_WINDOW_MS = 5 * 60_000
"""One row per door, principal, company, reason and outcome within this window."""
_DEDUPE_MAX_ENTRIES = 5_000
"""Bound on the dedupe memory: past it, expired entries go, then everything."""


@dataclass(frozen=True, slots=True)
class TodayOutcome:
  """What today's code did at the door:
  allow  the door ran as built (committed, read, or ran a tool that failed for another reason)
  stage  the door staged the write for a person to approve
  deny   refused, with the code of the check that refused
  """

  outcome: Literal["allow", "stage", "deny"]
  # The refusal code, for a deny.
  code: str | None = None
  # Who refused: the door's own gate, or the handler after the gate let the request through.
  by: Literal["gate", "handler"] | None = None
  # A dry run or test key: nothing was written either way.
  dry_run: bool = False


@dataclass(frozen=True, slots=True)
class ShadowAgentKey:
  """The key facts an agent principal is derived from (mandate.py)."""

  kind: AgentKeyKind
  scopes: Sequence[str]
  api_key_id: str | None
  agent_identity_id: str | None


@dataclass(frozen=True, slots=True)
class PersonShadowPrincipal:
  user_id: str
  kind: Literal["person"] = "person"


@dataclass(frozen=True, slots=True)
class AssistantShadowPrincipal:
  """The in-app assistant acting for the signed-in person: it stages every write today and never approves."""

  user_id: str
  kind: Literal["assistant"] = "assistant"


@dataclass(frozen=True, slots=True)
class AgentShadowPrincipal:
  user_id: str
  key: ShadowAgentKey
  company_access: Literal["read", "write"] | None = None
  kind: Literal["agent"] = "agent"


type ShadowPrincipal = PersonShadowPrincipal | AssistantShadowPrincipal | AgentShadowPrincipal

# The door's class, or a thunk for it; None or an outside door: no permission governs it, nothing to compare.
type DoorRuleSource = DoorRule | None | Callable[[], DoorRule | None]


@dataclass(frozen=True, slots=True)
class ShadowRequest:
  method: str
  pathname: str


@dataclass(frozen=True, slots=True)
class ShadowObservation:
  # Stable door key: 'session:<operation>', 'v1:<operation>', 'mcp:<tool>', 'ext:<extension><path>', 'assistant:<tool>'.
  door: str
  door_rule: DoorRuleSource
  company_id: str | None
  principal: ShadowPrincipal
  today: TodayOutcome
  method: str | None = None
  # The principal's role in the company (the sponsor's, for an agent), as the door read it. Without one the check is
  # skipped: the shadow never reads it itself.
  role: str | None = None
  action: Literal["call", "approve"] = "call"
  # A person's concrete request, to find a documented preset exception.
  request: ShadowRequest | None = None


def _noop(*_args: object) -> None:
  return None


def shadow_enabled() -> bool:
  return (settings.PERMISSIONS_SHADOW or "").strip().lower() != "off"


# -- Principals --------------------------------------------------------------------------------------------------------

_ASSISTANT_LEVELS: Mapping[Permission, MandateLevel] = MappingProxyType({p: "propose" for p in PERMISSIONS if PERMISSION_CATALOG[p].agent_may_hold})


def _principal_for(p: ShadowPrincipal, role: str) -> Principal:
  permissions = effective_person_permissions(role)
  if isinstance(p, PersonShadowPrincipal):
    return PersonPrincipal(permissions)
  if isinstance(p, AssistantShadowPrincipal):
    return AgentPrincipal(sponsor_permissions=permissions, levels=_ASSISTANT_LEVELS, high_risk_too={})
  mandate = derive_mandate(MandateKey(p.key.kind, p.key.scopes, p.company_access))
  return AgentPrincipal(sponsor_permissions=permissions, levels=mandate.levels, high_risk_too=mandate.high_risk_too)


# -- Comparison and classification -------------------------------------------------------------------------------------


def agrees(today: TodayOutcome, decision: Decision) -> bool:
  """Does decide() say what today's code did? `allow` means the door does what it does, so it agrees with a commit, a
  read and a door that always stages; `stage` agrees only with a staging, or with a dry run that wrote nothing."""
  if decision.outcome == "deny":
    return today.outcome == "deny"
  if today.outcome == "deny":
    return False
  if decision.outcome == "allow":
    return True
  if decision.outcome == "stage":
    return today.outcome == "stage" or today.dry_run is True
  return False


def _expected_because(obs: ShadowObservation, decision: Decision, role: str) -> str | None:
  if decision.reason == "AGENT_NEVER_HOLDS":
    return "AGENT_NEVER_HOLDS"
  if obs.today.outcome == "deny" and obs.today.by == "handler" and decision.outcome != "deny":
    return "HANDLER_CHECK"
  if isinstance(obs.principal, PersonShadowPrincipal) and obs.request is not None:
    return preset_exception_for(obs.request.method, obs.request.pathname, role)
  return None


def _to_row(obs: ShadowObservation, company_id: str, decision: Decision, role: str) -> ShadowRow:
  because = _expected_because(obs, decision, role)
  p = obs.principal
  code = obs.today.code if obs.today.code is not None else ("DRY_RUN" if obs.today.dry_run else None)
  return ShadowRow(
    company_id=company_id,
    user_id=p.user_id,
    agent_identity_id=p.key.agent_identity_id if isinstance(p, AgentShadowPrincipal) else None,
    api_key_id=p.key.api_key_id if isinstance(p, AgentShadowPrincipal) else None,
    principal_kind=p.kind,
    door=obs.door[:200],
    method=obs.method.upper()[:10] if obs.method else None,
    today_outcome=obs.today.outcome,
    today_code=code[:64] if code is not None else None,
    decide_outcome=decision.outcome,
    decide_reason=decision.reason,
    permission=decision.permission,
    expected=because is not None,
    expected_reason=because,
  )


# -- Dedupe ------------------------------------------------------------------------------------------------------------

_recent: dict[str, float] = {}


def _now() -> float:
  """Milliseconds since the epoch, as Date.now(); the dedupe test moves it."""
  return time.time() * 1000


def _principal_id(p: ShadowPrincipal) -> str:
  if isinstance(p, AgentShadowPrincipal):
    return f"agent:{p.key.api_key_id or p.key.agent_identity_id or p.user_id}"
  return f"{p.kind}:{p.user_id}"


def _dedupe_key(obs: ShadowObservation, company_id: str, reason: str) -> str:
  return "|".join([obs.door, obs.method or "", company_id, _principal_id(obs.principal), reason, obs.today.outcome])


def _claim(key: str) -> bool:
  """True the first time a key is seen within the window."""
  now = _now()
  until = _recent.get(key)
  if until is not None and until > now:
    return False
  if len(_recent) >= _DEDUPE_MAX_ENTRIES:
    for k, expiry in list(_recent.items()):
      if expiry <= now:
        del _recent[k]
    if len(_recent) >= _DEDUPE_MAX_ENTRIES:
      _recent.clear()
  _recent[key] = now + DEDUPE_WINDOW_MS
  return True


def reset_permission_shadow_for_tests() -> None:
  """Test-only: forget the dedupe window."""
  _recent.clear()


# -- After the response ------------------------------------------------------------------------------------------------

_tasks: set[asyncio.Task[None]] = set()


def _warn(message: str, err: BaseException) -> None:
  try:
    log.warn(message, {"error": str(err)})
  except Exception:
    # Logging must not raise either.
    pass


def _current_manager() -> Any:
  from api.worker import JobQueueManager

  try:
    return JobQueueManager.get()
  except (LookupError, RuntimeError):
    return None


def _write_in_process(row: ShadowRow) -> None:
  async def guarded() -> None:
    try:
      await shadow_writer.insert_shadow_row(row)
    except Exception as err:
      _warn("permission shadow write failed", err)

  try:
    task = asyncio.get_running_loop().create_task(guarded())
  except RuntimeError:
    # Outside a request and an event loop (a sync script): nothing can be scheduled without blocking the caller, and
    # the shadow never blocks, so the row is dropped.
    log.warn("permission shadow write skipped: no event loop", {"door": row["door"]})
    return
  _tasks.add(task)
  task.add_done_callback(_tasks.discard)


def _run_after_response(row: ShadowRow) -> None:
  manager = _current_manager()
  if manager is None:
    _write_in_process(row)
    return
  # Runs once the request (or actor run) has answered: the JobQueueManager flushes after it. A request or run that
  # raises drops its queued jobs, while the TS's after() still ran on the 500, so the row is then written in process.
  manager.enqueue_job(SHADOW_INSERT_ACTOR, dict(row))
  manager.on_discard(lambda: _write_in_process(row))


# -- The check ---------------------------------------------------------------------------------------------------------


def _resolve_door(rule: DoorRuleSource) -> DoorClass | None:
  found = rule() if callable(rule) else rule
  if found is None or is_outside_door(found):
    return None
  assert isinstance(found, DoorClass)
  return found


def _disagreement(obs: ShadowObservation, company_id: str, door: DoorClass, role: str) -> ShadowRow | None:
  """The row to write when decide() disagrees and the window has not seen it yet, else None."""
  decision = decide(DecideInput(_principal_for(obs.principal, role), door, obs.action))
  if agrees(obs.today, decision):
    return None
  if not _claim(_dedupe_key(obs, company_id, decision.reason)):
    return None
  return _to_row(obs, company_id, decision, role)


def shadow_permission(obs: ShadowObservation) -> None:
  """Compare decide() with what today's code did, and log a disagreement after the response. Never raises, never
  awaits, never changes anything the door returns."""
  try:
    if not shadow_enabled():
      return
    company_id = obs.company_id
    if not company_id:
      return
    door = _resolve_door(obs.door_rule)
    if door is None:
      return

    # No role read by the door (or no membership): nothing to compare.
    if not isinstance(obs.role, str) or len(obs.role) == 0:
      return
    row = _disagreement(obs, company_id, door, obs.role)
    if row is not None:
      _run_after_response(row)
  except Exception as err:
    _warn("permission shadow check failed", err)


# -- Door helpers ------------------------------------------------------------------------------------------------------

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def session_shadow(*, door: str, method: str, pathname: str, company_id: str, user_id: str, role: str | None) -> Callable[[TodayOutcome], None]:
  """The recorder for one cookie-session request (with_route_context, the integration dispatcher): call it once with
  what the request's checks did. The door is the session door catalog's (session_request_door), which classifies
  writes; a read method, an unknown role or the switch off answers a no-op."""
  try:
    upper = method.upper()
    if not shadow_enabled() or upper in _SAFE_METHODS or not role:
      return _noop
    recorded = False

    def record(today: TodayOutcome) -> None:
      nonlocal recorded
      if recorded:
        return
      recorded = True
      shadow_permission(
        ShadowObservation(
          door=door,
          method=upper,
          door_rule=lambda: session_request_door(upper, pathname),
          company_id=company_id,
          principal=PersonShadowPrincipal(user_id),
          role=role,
          today=today,
          request=ShadowRequest(upper, pathname),
        )
      )

    return record
  except Exception as err:
    _warn("permission shadow check failed", err)
    return _noop


@dataclass(frozen=True, slots=True)
class AgentShadowTarget:
  """Where an agent's call landed: the company, the sponsor's role there when the door read it, the key's access to
  it."""

  company_id: str | None
  role: str | None = None
  company_access: Literal["read", "write"] | None = None


def agent_shadow(
  *, door: str, method: str | None, user_id: str, key: ShadowAgentKey, door_rule: DoorRuleSource
) -> Callable[[TodayOutcome, AgentShadowTarget], None]:
  """The recorder for one API-key request (REST v1, MCP): call it with what the request's checks did, once per company
  the call acts in. The switch off answers a no-op."""
  try:
    if not shadow_enabled():
      return _noop

    def record(today: TodayOutcome, target: AgentShadowTarget) -> None:
      shadow_permission(
        ShadowObservation(
          door=door,
          method=method,
          door_rule=door_rule,
          company_id=target.company_id,
          principal=AgentShadowPrincipal(user_id, key, target.company_access),
          role=target.role,
          today=today,
        )
      )

    return record
  except Exception as err:
    _warn("permission shadow check failed", err)
    return _noop


@dataclass(frozen=True, slots=True)
class AssistantShadowRecorder:
  # The tool returned (a staged operation or not).
  settled: Callable[[bool, bool], None]
  # The tool raised.
  failed: Callable[[BaseException], None]


def assistant_shadow(*, tool_name: str, company_id: str, user_id: str, role: str | None, door_rule: Callable[[], DoorRule | None]) -> AssistantShadowRecorder:
  """The recorder for one tool call of the in-app assistant, acting for the signed-in person: `settled` when the tool
  returned (a staged operation or not), `failed` when it raised. An unknown role or the switch off answers a no-op."""
  noop = AssistantShadowRecorder(settled=_noop, failed=_noop)
  try:
    if not shadow_enabled() or not role:
      return noop
    resolved: list[DoorRule | None] = []

    def resolve_once() -> DoorRule | None:
      if not resolved:
        resolved.append(door_rule())
      return resolved[0]

    def record(today: TodayOutcome) -> None:
      shadow_permission(
        ShadowObservation(
          door=f"assistant:{tool_name}",
          method=None,
          door_rule=resolve_once,
          company_id=company_id,
          principal=AssistantShadowPrincipal(user_id),
          role=role,
          today=today,
        )
      )

    def settled(staged: bool, dry_run: bool) -> None:
      record(TodayOutcome("stage" if staged else "allow", dry_run=dry_run))

    def failed(err: BaseException) -> None:
      try:
        found = resolve_once()
        staging = isinstance(found, DoorClass) and found.stageable
        record(today_from_tool_failure(err, staging))
      except Exception as failure:
        _warn("permission shadow check failed", failure)

    return AssistantShadowRecorder(settled=settled, failed=failed)
  except Exception as err:
    _warn("permission shadow check failed", err)
    return noop


def _field(value: object, name: str) -> object:
  if isinstance(value, Mapping):
    return value.get(name)
  return getattr(value, name, None)


def error_code(err: object) -> str | None:
  """A raised error's code, when it carries one."""
  code = _field(err, "code")
  if isinstance(code, str):
    return code
  nested = _field(_field(err, "error"), "code")
  return nested if isinstance(nested, str) else None


def today_from_tool_failure(err: object, staging: bool) -> TodayOutcome:
  """What a tool's failure says about today's permission outcome: a refusal (a code answered 403, such as FORBIDDEN
  from require_company_admin) is a deny by the handler; any other failure means the checks let the call through, as a
  staging (`staging`) or as a direct call."""
  code = error_code(err)
  entry = get_error_entry(code) if code else None
  if code and entry is not None and entry.http_status == 403:
    return TodayOutcome("deny", code=code, by="handler")
  return TodayOutcome("stage" if staging else "allow")
