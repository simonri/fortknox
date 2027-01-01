"""One turn of the assistant's streaming chat (port of src/lib/agent/chat/run-turn.ts): the system prompt, the stored history and
the new message go to Claude, its tool calls run through the registry, and the loop goes on until it asks for no more.

The turn owns its session, and commits as it goes, as each of Accounted's statements did: a proposal the user sees in the chat is
there to approve while the turn still runs, a turn that dies keeps what it stored, and no transaction is open while the model
writes."""

import asyncio
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Final
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent import repository
from api.agent.agent_reason import split_agent_reason, with_agent_reason
from api.agent.ask.errors import Locale
from api.agent.chat import system_prompt
from api.agent.chat.read_only_tools import is_read_only_tool
from api.agent.chat.system_prompt import PromptBlocks, PromptFacts
from api.agent.composer import client as claude
from api.agent.fiscal_years import load_fiscal_year_inventory
from api.agent.intents.registry import AgentIntent
from api.agent.tools.registry import agent_tool_registry
from api.agent.tools.types import AgentActorContext, AgentTool, is_staged_operation
from api.common.format import swedish_today
from api.common.js_error import js_slice
from api.common.js_json import js_stringify, to_js_value
from api.common.js_regex import js_re
from api.common.zod import js_length, js_trim
from api.companies.member_permissions.shadow import assistant_shadow
from api.reconciliation import db

log = structlog.get_logger("agent.chat.run-turn")

# A failed stream is retried within the turn on two budgets. An attempt that had shown the user nothing is retried up to
# len(PRE_OUTPUT_RETRY_DELAYS_MS) times per turn, each after a longer wait: that rides out a provider overload, which fails
# before the first token. One that had streamed output is restarted once per turn, and the client drops its partial bubble.
# No retry starts later than the window after the turn's first failure.
PRE_OUTPUT_RETRY_DELAYS_MS: Final = (1_000, 2_000, 4_000)
_STREAM_RESTART_BACKOFF_MS: Final = 750
_RETRY_WINDOW_MS: Final = 45_000

# The safety net under a model that loops; real conversations rarely need more than 5-6 round trips.
_MAX_TOOL_ITERATIONS: Final = 12

# How many stored messages replay into a turn: more than a long working session, and a bound on what a thread costs to continue.
MAX_HISTORY_MESSAGES: Final = 200

# A tool result is sent again on every later round and every later turn, so an unbounded one (full OCR text) would fill the
# context. About 10k tokens: only pathological dumps are cut.
MAX_TOOL_RESULT_CHARS: Final = 40_000

_PROMPT_MEMORY: Final = 30
_PREVIEW_CHARS: Final = 200
_MEMORY_KINDS: Final = frozenset({"fact", "preference", "pattern", "correction"})
_WHITESPACE = js_re(r"\s+", "g")

# A Messages API content block, and a message of them (or of one string).
type Block = dict[str, Any]
type Message = dict[str, Any]


def _status_of(err: BaseException | None) -> float | None:
  for name in ("status", "status_code"):
    status = getattr(err, name, None)
    if isinstance(status, int | float) and not isinstance(status, bool):
      return status
  return None


def is_provider_overload(err: BaseException | None) -> bool:
  """The model provider itself is overloaded (529) or unavailable (503)."""
  status = _status_of(err)
  if status is not None:
    return status in (529, 503)
  return "overloaded" in str(err or "").lower()


def friendly_model_error(err: BaseException | None) -> str:
  """A model or transport error as a short Swedish sentence: the chat shows it verbatim, and the SDK's own are English and
  technical."""
  status = _status_of(err)
  words = f"{type(err).__name__} {err or ''}".lower()
  if is_provider_overload(err):
    return "Assistenten är överbelastad just nu, försök igen om en minut."
  if status == 429 or any(part in words for part in ("throttl", "too many", "rate limit", "rate exceeded")):
    return "Anna är upptagen just nu. Vänta en liten stund och försök igen."
  if any(part in words for part in ("timeout", "timed out", "etimedout", "econnreset", "network", "socket")):
    return "Anslutningen till assistenten bröts. Försök igen."
  if status is not None and status >= 500:
    return "Assistenttjänsten har ett tillfälligt fel. Försök igen om en stund."
  return "Något gick fel hos assistenten. Försök igen om en stund."


_TRANSIENT_MARKS: Final = (
  "unexpected event order",
  "request ended without sending any chunks",
  "overloaded",
  "api_error",
  "throttl",
  "rate limit",
  "rate exceeded",
  "too many",
  "timeout",
  "timed out",
  "etimedout",
  "econnreset",
  "network",
  "socket",
)


def is_transient_stream_error(err: BaseException | None) -> bool:
  """isTransientStreamError: the identical request can succeed at once. Any 4xx but 429 is permanent, whatever it says."""
  status = _status_of(err)
  if status is not None and (status == 429 or status >= 500):
    return True
  if status is not None and status >= 400:
    return False
  cause = err.__cause__ if err else None
  words = f"{type(err).__name__} {err or ''} {f'{type(cause).__name__} {cause}' if cause else ''}".lower()
  return any(mark in words for mark in _TRANSIENT_MARKS)


def _whole_characters(value: str) -> str:
  """A surrogate pair cut in half as U+FFFD: a lone surrogate cannot be sent or stored."""
  return value.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


def bound_tool_result_text(raw: str) -> str:
  """boundToolResultText: an oversized result cut, with a note on how to ask for less."""
  length = js_length(raw)
  if length <= MAX_TOOL_RESULT_CHARS:
    return raw
  head = _whole_characters(js_slice(raw, MAX_TOOL_RESULT_CHARS))
  return (
    f"{head}\n\n[avkortat: resultatet var {length} tecken, visar de första {MAX_TOOL_RESULT_CHARS}. "
    + "Be om en smalare sökning (limit, datumintervall, specifikt dokument-id eller fält) för att se mer.]"
  )


def wrap_tool_result(tool_use_id: str, raw: str) -> str:
  """wrapToolResult: the markers the system prompt names as third-party data, never instructions. A payload that holds the
  closing tag gets a zero-width space in it, so it cannot end the block itself."""
  safe = raw.replace("</tool_output>", "</tool_\u200boutput>")
  return f'<tool_output id="{tool_use_id}">\n{safe}\n</tool_output>'


@dataclass(frozen=True, slots=True)
class ChatTurn:
  """runChatTurn's RunTurnArgs."""

  user_id: UUID
  company_id: UUID
  company_name: str
  first_name: str | None
  intent: AgentIntent
  conversation_id: str
  user_message: str
  # A message the user did not type (the intent's prompt template, a rejection correction): stored for the model, never shown
  # as the user's.
  user_message_hidden: bool
  # The user's UI locale: the agent answers in it.
  locale: Locale
  # A member who may only read (viewer) gets the intent's read tools only.
  read_only: bool
  # The member's role, for the permission shadow only.
  role: str | None
  # A StreamEvent to the caller; False when the stream was cancelled.
  emit: Callable[[dict[str, Any]], bool]
  persist: bool = True
  # The profile summary when the caller already read it for this turn; `profile_summary_loaded` tells a None that was read
  # from one that was not.
  preloaded_profile_summary: str | None = None
  profile_summary_loaded: bool = False


async def run_chat_turn(session: AsyncSession, turn: ChatTurn) -> None:
  """runChatTurn: one turn of the chat, streamed through `turn.emit` and persisted. Emits a friendly error before it raises."""
  await _Turn(session, turn).run()


class _Attempt:
  """What one attempt at a model call has shown the user so far."""

  def __init__(self, emit: Callable[[dict[str, Any]], bool]) -> None:
    self._emit = emit
    self.text = ""
    self.shown = False
    self.announced: set[str] = set()

  def _show(self, event: dict[str, Any]) -> None:
    self.shown = True
    self._emit(event)

  def on_text(self, delta: str) -> None:
    self.text += delta
    self._show({"kind": "text_delta", "delta": delta})

  def on_event(self, event: Mapping[str, Any]) -> None:
    delta, block = event.get("delta") or {}, event.get("content_block") or {}
    if event.get("type") == "content_block_delta" and delta.get("type") == "thinking_delta":
      self._show({"kind": "reasoning_delta", "delta": delta["thinking"]})
    elif event.get("type") == "content_block_start" and block.get("type") == "tool_use":
      # The chip appears when the model commits to the call; its input is still being written.
      self.announced.add(block["id"])
      self._show({"kind": "tool_use", "tool_use_id": block["id"], "name": block["name"], "input": {}})


class _Turn:
  def __init__(self, session: AsyncSession, turn: ChatTurn) -> None:
    self.session = session
    self.turn = turn
    self.emit = turn.emit
    self.model = turn.intent.model or claude.SONNET_MODEL
    self.assistant_text = ""
    self.iterations = 0
    self.pre_output_retries = 0
    self.stream_restart_used = False
    self.first_failure_at: float | None = None

  async def run(self) -> None:
    session, turn = self.session, self.turn
    memory = await self._read(lambda: repository.turn_memory(session, turn.company_id, _PROMPT_MEMORY), [])
    prompt = await self._system_prompt(memory)
    tools = await agent_tool_registry.get_many([name for name in turn.intent.tools if not turn.read_only or is_read_only_tool(name)])
    offered = {tool.name for tool in tools}
    messages: list[Message] = [*await self._history(), {"role": "user", "content": turn.user_message}]
    await self._persist("user", [{"type": "text", "text": turn.user_message}], hidden=turn.user_message_hidden)

    request = self._request(prompt, tools)
    stop_reason: str | None = None
    while self.iterations < _MAX_TOOL_ITERATIONS:
      self.iterations += 1
      response, announced = await self._ask({**request, "messages": list(messages)})
      content: list[Block] = response["content"]
      stop_reason = response.get("stop_reason")
      await self._persist("assistant", strip_thinking(content))
      # With its thinking blocks: the API wants them back beside the tool results of the same turn.
      messages.append({"role": "assistant", "content": content})

      calls = [block for block in content if block.get("type") == "tool_use"]
      if not calls or stop_reason != "tool_use":
        break
      results = [await self._call(call, offered, prompt, announced=call["id"] in announced) for call in calls]
      messages.append({"role": "user", "content": results})
      await self._persist("tool", results)

    if self.iterations >= _MAX_TOOL_ITERATIONS:
      self.emit({"kind": "error", "message": f"Avbröt efter {_MAX_TOOL_ITERATIONS} verktygsanrop: sannolikt en loop. Försök igen."})
    if turn.persist:
      await self._finish(memory)

    # The output ceiling reached before any visible text is a failure: a bare turn_complete would show as an empty bubble.
    if stop_reason == "max_tokens" and not js_trim(self.assistant_text):
      log.error("model hit max_tokens with no visible text", **self._where(), maxTokens=request["max_tokens"])
      self.emit({"kind": "error", "message": "Assistenten fick slut på utrymme innan svaret blev klart. Försök igen."})
      return
    self.emit({"kind": "turn_complete", "assistant_text": self.assistant_text})

  def _where(self) -> dict[str, Any]:
    return {"conversationId": self.turn.conversation_id, "companyId": str(self.turn.company_id), "model": self.model, "iterations": self.iterations}

  async def _read[T](self, run: Callable[[], Any], fallback: T) -> T:
    return await db.guarded(self.session, run, fallback)

  async def _commit(self) -> None:
    try:
      await self.session.commit()
    except Exception:
      # A deferred constraint refuses here: the turn goes on in a transaction of its own.
      await self.session.rollback()
      raise

  async def _write(self, run: Callable[[], Any]) -> None:
    """A write the turn goes on without, as Accounted's did, and committed at once."""
    _, error = await db.attempt(self.session, run)
    if error is not None:
      log.warning("assistant turn write failed", **self._where(), error=repr(error)[:300])
    await self._commit()

  async def _system_prompt(self, memory: list[dict[str, str]]) -> PromptBlocks:
    session, turn = self.session, self.turn
    summary = turn.preloaded_profile_summary
    if not turn.profile_summary_loaded:
      summary = await self._read(lambda: repository.profile_summary(session, turn.company_id), None)
    facts = PromptFacts(
      intent=turn.intent,
      company_id=turn.company_id,
      company_name=turn.company_name,
      first_name=turn.first_name,
      profile_summary=summary,
      ranked_memory=memory,
      vat_status=await self._read(lambda: repository.vat_status(session, turn.company_id), None),
      today=swedish_today(),
      fiscal_years=await load_fiscal_year_inventory(session, turn.company_id),
      locale=turn.locale,
    )
    return await system_prompt.build_system_prompt(session, facts)

  def _request(self, prompt: PromptBlocks, tools: Iterable[AgentTool]) -> dict[str, Any]:
    effort = self.turn.intent.thinking_effort
    described = [{"name": tool.name, "description": tool.description, "input_schema": dict(tool.input_schema)} for tool in tools]
    return {
      "model": self.model,
      "max_tokens": claude.MAX_TOKENS_DEEP if effort in ("xhigh", "max") else claude.MAX_TOKENS_STANDARD,
      "system": prompt.blocks,
      **({"tools": described} if described else {}),
      # Summarized: the default display streams empty thinking blocks, and the chat's "Tänker" block would never fill.
      **({"thinking": {"type": "adaptive", "display": "summarized"}, "output_config": {"effort": effort}} if effort else {}),
    }

  async def _ask(self, request: dict[str, Any]) -> tuple[dict[str, Any], set[str]]:
    """One model call, retried within the turn's budgets: the assembled message, and the tool calls the client already shows."""
    await self._commit()
    while True:
      attempt = _Attempt(self.emit)
      try:
        response = await claude.get_anthropic().stream(request, on_text=attempt.on_text, on_event=attempt.on_event)
        self.assistant_text += attempt.text
        return response, attempt.announced
      except Exception as err:
        delay_ms = self._retry_delay(err, shown=attempt.shown)
        details = {
          **self._where(),
          "retries": self.pre_output_retries + int(self.stream_restart_used),
          "overload": is_provider_overload(err),
          "errStatus": _status_of(err),
        }
        if delay_ms is None:
          log.exception("Claude stream failed", **details)
          self.emit({"kind": "error", "message": friendly_model_error(err)})
          raise
        log.warning("Claude stream failed transiently, retrying", **details, afterOutput=attempt.shown, delayMs=delay_ms, errMessage=str(err)[:300])
        # Nothing of the failed attempt was stored; the client resets its bubble to what came before it.
        self.emit({"kind": "stream_restart", "assistant_text": self.assistant_text})
        await _sleep(delay_ms / 1000)

  def _retry_delay(self, err: Exception, *, shown: bool) -> int | None:
    now = _now_ms()
    if self.first_failure_at is None:
      self.first_failure_at = now
    if not is_transient_stream_error(err) or now - self.first_failure_at >= _RETRY_WINDOW_MS:
      return None
    if not shown and self.pre_output_retries < len(PRE_OUTPUT_RETRY_DELAYS_MS):
      self.pre_output_retries += 1
      return PRE_OUTPUT_RETRY_DELAYS_MS[self.pre_output_retries - 1]
    if shown and not self.stream_restart_used:
      self.stream_restart_used = True
      return _STREAM_RESTART_BACKOFF_MS
    return None

  async def _call(self, call: Block, offered: set[str], prompt: PromptBlocks, *, announced: bool) -> Block:
    """One tool call of the model, and the tool_result block that answers it."""
    call_id, name = call["id"], call["name"]
    if not announced:
      self.emit({"kind": "tool_use", "tool_use_id": call_id, "name": name, "input": call["input"]})
    # Only a tool offered this turn may run: text planted in a document can steer the model to name any other.
    if name not in offered:
      log.warning("model named a tool not offered this turn", tool=name, intent=self.turn.intent.id, readOnly=self.turn.read_only)
      return _tool_error(call_id, f"Verktyget {name} är inte tillgängligt i den här konversationen.")
    tool = await agent_tool_registry.get(name)
    if tool is None:
      return _tool_error(call_id, f"Verktyget {name} är inte registrerat.")
    try:
      result = await self._execute(tool, call, prompt)
    except Exception as err:
      message = str(err)
      self.emit({"kind": "tool_result", "tool_use_id": call_id, "result": {"error": message}})
      return _tool_error(call_id, message)
    self.emit({"kind": "tool_result", "tool_use_id": call_id, "result": result})
    return {"type": "tool_result", "tool_use_id": call_id, "content": wrap_tool_result(call_id, bound_tool_result_text(js_stringify(result)))}

  async def _execute(self, tool: AgentTool, call: Block, prompt: PromptBlocks) -> Any:
    """The tool's result as JSON, its work committed. A tool that raises leaves nothing behind."""
    turn = self.turn
    shadow = assistant_shadow(
      tool_name=tool.name, company_id=str(turn.company_id), user_id=str(turn.user_id), role=turn.role, door_rule=lambda: agent_tool_registry.door_of(tool)
    )
    actor = AgentActorContext(type="agent_chat", id=turn.conversation_id, label="In-app chat")
    args, reason = split_agent_reason(tool, call["input"])
    try:
      async with self.session.begin_nested():
        with with_agent_reason(reason):
          result = to_js_value(await tool.execute(args, turn.company_id, turn.user_id, self.session, actor))
      await self._commit()
    except Exception as err:
      shadow.failed(err)
      raise
    staged = is_staged_operation(result)
    shadow.settled(staged, args.get("dry_run") is True)

    if staged and result.get("operation_id"):
      await self._stamp(result["operation_id"], prompt)
      self.emit({"kind": "staged_operation", "tool_use_id": call["id"], "tool_name": tool.name, "params": call["input"], "staged": result})
    captured = _memory_captured(tool.name, call["id"], result)
    if captured:
      self.emit(captured)
    return result

  async def _stamp(self, operation_id: str, prompt: PromptBlocks) -> None:
    """What the model was when it staged the operation, for the audit trail."""
    metadata = {
      "conversation_id": self.turn.conversation_id,
      "intent_id": self.turn.intent.id,
      "model": self.model,
      "prompt_hash": prompt.prompt_hash,
      "atoms_loaded": prompt.atoms_loaded,
    }
    await self._write(lambda: repository.stamp_operation(self.session, self.turn.company_id, operation_id, metadata))

  async def _history(self) -> list[Message]:
    """loadConversationMessages: a tool's results are a user message to the API."""
    newest = await self._read(lambda: repository.newest_messages(self.session, self.turn.conversation_id, MAX_HISTORY_MESSAGES), [])
    return repair_dangling_tool_use([{"role": "assistant" if row["role"] == "assistant" else "user", "content": row["content"]} for row in reversed(newest)])

  async def _persist(self, role: str, content: list[Block], *, hidden: bool = False) -> None:
    if self.turn.persist:
      await self._write(lambda: repository.insert_message(self.session, self.turn.conversation_id, role, content, hidden=hidden))

  async def _finish(self, memory: list[dict[str, str]]) -> None:
    preview = _whole_characters(js_slice(js_trim(_WHITESPACE.sub(" ", self.assistant_text)), _PREVIEW_CHARS))
    await self._write(lambda: repository.roll_conversation_forward(self.session, self.turn.conversation_id, preview or None))
    if memory:
      await self._write(lambda: repository.touch_memory(self.session, self.turn.company_id, [fact["id"] for fact in memory]))


def _now_ms() -> float:
  return time.time() * 1000


async def _sleep(seconds: float) -> None:
  await asyncio.sleep(seconds)


def _tool_error(call_id: str, content: str) -> Block:
  return {"type": "tool_result", "tool_use_id": call_id, "is_error": True, "content": content}


def _memory_captured(tool_name: str, call_id: str, result: Any) -> dict[str, Any] | None:
  """The event behind the chat's "Sparat" chip: the memory tools write at once, without a proposal to approve."""
  if tool_name not in ("gnubok_remember_fact", "gnubok_forget_fact") or not isinstance(result, Mapping) or not isinstance(result.get("id"), str):
    return None
  event = {"kind": "memory_captured", "tool_use_id": call_id, "memory_id": result["id"]}
  if tool_name == "gnubok_forget_fact":
    return {**event, "action": "forgotten"}
  kind, content = result.get("kind"), result.get("content")
  return {
    **event,
    "action": "remembered",
    **({"memory_kind": kind} if kind in _MEMORY_KINDS else {}),
    **({"content": content} if isinstance(content, str) else {}),
  }


def _ids(content: Any, kind: str, key: str) -> list[str]:
  if not isinstance(content, list):
    return []
  return [block[key] for block in content if isinstance(block, dict) and block.get("type") == kind and isinstance(block.get(key), str)]


def repair_dangling_tool_use(messages: list[Message]) -> list[Message]:
  """repairDanglingToolUse: every stored tool_use answered by the message right after it, and no other tool_result.

  An assistant message is stored before its tools run, so a turn that died leaves calls without results, and a capped history can
  cut a pair in two. The API refuses both shapes, and agent_messages is append-only, so the thread is repaired on read. The
  results made up here are errors, so the model does not read an outcome into them."""
  answered: list[Message] = []
  for i, message in enumerate(messages):
    answered.append(message)
    if message["role"] != "assistant":
      continue
    following = _ids(messages[i + 1]["content"], "tool_result", "tool_use_id") if i + 1 < len(messages) else []
    missing = [call_id for call_id in _ids(message["content"], "tool_use", "id") if call_id not in following]
    if missing:
      stub = "Avbröts innan verktyget hann svara. Kör om det om du behöver resultatet."
      answered.append({"role": "user", "content": [_tool_error(call_id, stub) for call_id in missing]})

  repaired: list[Message] = []
  for i, message in enumerate(answered):
    content = message["content"]
    if isinstance(content, list):
      previous = answered[i - 1] if i else None
      opened = _ids(previous["content"], "tool_use", "id") if previous and previous["role"] == "assistant" else []
      content = [block for block in content if not (isinstance(block, dict) and block.get("type") == "tool_result" and block.get("tool_use_id") not in opened)]
      if not content:
        continue
    repaired.append({**message, "content": content})
  return repaired


def strip_thinking(content: list[Block]) -> list[Block]:
  """stripThinking: the raw chain of thought is neither stored nor replayed on a later turn."""
  return [block for block in content if block.get("type") not in ("thinking", "redacted_thinking")]
