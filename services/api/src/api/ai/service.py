"""The AI service over the OpenAI chat-completions API (ports lib/ai/services/anthropic-family.ts and
lib/ai/services/openai-compatible.ts).

Two backends, one wire format:
- OpenRouter carries Claude, the hosted path Accounted ran on Bedrock / the direct Anthropic API. It keeps the
  Anthropic-family behaviour: forced tool choice for structured output, the system prompt marked as a prompt-cache
  breakpoint on document reads, PDFs read natively.
- An OpenAI-compatible endpoint (AI_BASE_URL + AI_API_KEY, a Swedish inference provider or a local model) keeps the
  BYO quirks: PDFs rasterized by default, AI_VISION=false skips images and PDFs honestly, JSON in prose unless
  AI_STRICT_JSON opts into response_format json_schema.

Each keeps its own bounded read-only tool loop: OpenRouter the Anthropic family's hand-written one (max_steps turns,
then a forced text-only turn), the OpenAI-compatible endpoint the AI SDK's `stopWhen: stepCountIs(maxSteps)` loop
that Accounted ran it through (`_sdk_tool_loop`).
"""

import base64
import json
import secrets
import string
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx
import structlog

from api.ai.config import DEFAULT_CLAUDE_MODEL, ResolvedAiConfig, capabilities_for
from api.ai.errors import AiOutputError, AiRequestError, NoObjectGeneratedError, NoOutputGeneratedError
from api.ai.json import extract_json_object, json_parse
from api.ai.provider import AiProvider, to_provider_model_id
from api.ai.rasterize_pdf import rasterize_pdf
from api.ai.types import (
  AiCapabilities,
  AiChatTurn,
  AiDocumentInput,
  AiTier,
  AiToolDef,
  AiUsage,
  ExtractFromDocumentRequest,
  ExtractFromDocumentResult,
  ExtractionOk,
  ExtractionSkipped,
  GenerateStructuredRequest,
  GenerateStructuredResult,
  GenerateTextRequest,
  GenerateTextResult,
  ImageDocument,
  PdfDocument,
  TextDocument,
)
from api.common.js_json import js_stringify, to_js_value
from api.logging import Logger
from api.settings import settings

log: Logger = structlog.get_logger()

DEFAULT_MAX_STEPS = 4
TIMEOUT_SECONDS = 120

# Bound a serialized tool result before it enters the model context (boundToolResultText in
# lib/agent/chat/run-turn.ts: ~10k tokens). Unbounded, one large read (full OCR text, a big ledger report) is re-sent
# on every later loop turn and can eat the whole max_tokens budget before the model produces any visible text.
MAX_TOOL_RESULT_CHARS = 40_000

EMPTY_USAGE = AiUsage(input_tokens=0, output_tokens=0, cache_creation_input_tokens=0, cache_read_input_tokens=0)


def _utf16_len(text: str) -> int:
  return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _utf16_slice(text: str, end: int) -> str:
  return text.encode("utf-16-le", "surrogatepass")[: end * 2].decode("utf-16-le", "surrogatepass")


def bound_tool_result(raw: str) -> str:
  length = _utf16_len(raw)
  if length <= MAX_TOOL_RESULT_CHARS:
    return raw
  head = _utf16_slice(raw, MAX_TOOL_RESULT_CHARS)
  return (
    f"{head}\n\n[avkortat: resultatet var {length} tecken, visar de första {MAX_TOOL_RESULT_CHARS}. "
    + "Be om en smalare sökning (limit, datumintervall, specifikt id eller fält) för att se mer.]"
  )


def _add_usage(a: AiUsage, b: AiUsage) -> AiUsage:
  """Usage summed across the turns of a tool loop, so the reported cost is truthful."""

  def s(x: int | None, y: int | None) -> int:
    return (x or 0) + (y or 0)

  return AiUsage(
    input_tokens=s(a.input_tokens, b.input_tokens),
    output_tokens=s(a.output_tokens, b.output_tokens),
    cache_creation_input_tokens=s(a.cache_creation_input_tokens, b.cache_creation_input_tokens),
    cache_read_input_tokens=s(a.cache_read_input_tokens, b.cache_read_input_tokens),
  )


def usage_of(response: dict[str, Any]) -> AiUsage:
  usage = response.get("usage") or {}
  details = usage.get("prompt_tokens_details") or {}
  return AiUsage(
    input_tokens=usage.get("prompt_tokens"),
    output_tokens=usage.get("completion_tokens"),
    cache_creation_input_tokens=details.get("cache_write_tokens"),
    cache_read_input_tokens=details.get("cached_tokens"),
  )


def sdk_usage_of(response: dict[str, Any]) -> AiUsage:
  """Usage as @ai-sdk/openai-compatible 2.0.69 reported it (convertOpenAICompatibleChatUsage): with a usage object,
  missing token counts are 0 and cache writes are never reported; without one, everything is unknown."""
  usage = response.get("usage")
  if not isinstance(usage, dict):
    return AiUsage(input_tokens=None, output_tokens=None, cache_creation_input_tokens=None, cache_read_input_tokens=None)
  details = usage.get("prompt_tokens_details") or {}
  read = details.get("cached_tokens")
  prompt, completion = usage.get("prompt_tokens"), usage.get("completion_tokens")
  return AiUsage(
    input_tokens=prompt if prompt is not None else 0,
    output_tokens=completion if completion is not None else 0,
    cache_creation_input_tokens=None,
    cache_read_input_tokens=read if read is not None else 0,
  )


def _choice(response: dict[str, Any]) -> dict[str, Any]:
  try:
    choice = response["choices"][0]
  except (KeyError, IndexError, TypeError) as e:
    raise AiOutputError("Malformed completion response") from e
  if not isinstance(choice, dict):
    raise AiOutputError("Malformed completion response")
  return choice


def text_of(response: dict[str, Any]) -> str:
  content = (_choice(response).get("message") or {}).get("content")
  if isinstance(content, str):
    return content.strip()
  if isinstance(content, list):
    return "".join(part.get("text", "") for part in content if isinstance(part, dict) and part.get("type") == "text").strip()
  return ""


def messages_for(prompt: str, history: list[AiChatTurn]) -> list[dict[str, Any]]:
  """Earlier turns as real message turns, then the prompt as the final user message. With no history this is
  exactly the single-message array a single-turn call sends."""
  return [*({"role": t.role, "content": t.text} for t in history), {"role": "user", "content": prompt}]


def _data_url(media_type: str, data: bytes) -> str:
  return f"data:{media_type};base64,{base64.b64encode(data).decode()}"


def document_content(document: AiDocumentInput, instruction: str) -> list[dict[str, Any]]:
  """User content parts for one document + trailing instruction (buildAnthropicDocumentContent): a pure function
  of the two. A PDF goes as a native file part. Without a file name it is "document.pdf": the TS omitted `filename`
  on the openai-compatible path and @ai-sdk/openai-compatible 2.0.69 then sent `part.filename ?? "document.pdf"`."""
  tail = {"type": "text", "text": instruction}
  match document:
    case TextDocument(text=text):
      return [{"type": "text", "text": text}, tail]
    case PdfDocument(data=data, file_name=file_name):
      return [{"type": "file", "file": {"filename": file_name or "document.pdf", "file_data": _data_url("application/pdf", data)}}, tail]
    case ImageDocument(data=data, media_type=media_type):
      return [{"type": "image_url", "image_url": {"url": _data_url(media_type, data)}}, tail]


def _function_tool(name: str, description: str | None, parameters: dict[str, Any]) -> dict[str, Any]:
  function: dict[str, Any] = {"name": name}
  if description:
    function["description"] = description
  function["parameters"] = parameters
  return {"type": "function", "function": function}


@dataclass(frozen=True, slots=True)
class _SdkToolCall:
  call_id: str
  name: str
  input: Any
  error: str | None  # set on an invalid call (unknown tool, unparseable arguments): the text fed back instead


_ID_ALPHABET = string.digits + string.ascii_letters


def _has_forbidden_prototype(value: Any) -> bool:
  """secure-json-parse's check (the SDK's secureJsonParse): a `__proto__` key, or a `constructor` object holding
  `prototype`, anywhere in the parsed value."""
  if isinstance(value, list):
    return any(_has_forbidden_prototype(v) for v in value)
  if not isinstance(value, dict):
    return False
  if "__proto__" in value:
    return True
  ctor = value.get("constructor")
  if isinstance(ctor, dict) and "prototype" in ctor:
    return True
  return any(_has_forbidden_prototype(v) for v in value.values())


def _secure_json_parse(text: str) -> Any:
  value = json_parse(text)
  if _has_forbidden_prototype(value):
    raise ValueError("Object contains forbidden prototype property")
  return value


def _step_text(response: dict[str, Any]) -> str:
  """The step's text as the AI SDK's Output.object parses it: the content's text parts joined, untrimmed."""
  content = (_choice(response).get("message") or {}).get("content")
  if isinstance(content, str):
    return content
  if isinstance(content, list):
    return "".join(part.get("text", "") for part in content if isinstance(part, dict) and part.get("type") == "text")
  return ""


def sdk_output_object(response: dict[str, Any]) -> Any:
  """`result.output` of the AI SDK's generateText with `Output.object({ schema: jsonSchema(...) })` (ai 6.0.259).

  The output is parsed only when the last step finished with 'stop' (the provider's finish_reason 'stop'; anything
  else maps to length, content-filter, tool-calls or other); otherwise reading it throws NoOutputGeneratedError. A
  'stop' text that secureJsonParse refuses throws NoObjectGeneratedError. jsonSchema() carries no validator, so the
  parsed value is not checked against the schema."""
  if _choice(response).get("finish_reason") != "stop":
    raise NoOutputGeneratedError()
  text = _step_text(response)
  try:
    return _secure_json_parse(text)
  except (ValueError, RecursionError) as e:
    raise NoObjectGeneratedError(text=text) from e


def _sdk_tool_call(call: dict[str, Any], by_name: dict[str, AiToolDef]) -> _SdkToolCall:
  """One tool call of a response as the SDK's parseToolCall reads it (no repair function, schemas without validate)."""
  function = call.get("function") or {}
  name = function.get("name")
  name = name if isinstance(name, str) else ""
  raw = function.get("arguments")
  raw = raw if isinstance(raw, str) else ""
  call_id = call.get("id")
  if not isinstance(call_id, str):
    call_id = "".join(secrets.choice(_ID_ALPHABET) for _ in range(16))  # the provider's generateId()

  if name not in by_name:
    try:
      parsed: Any = _secure_json_parse(raw)
    except (ValueError, RecursionError):
      parsed = raw
    error = f"Model tried to call unavailable tool '{name}'. Available tools: {', '.join(by_name)}."
    return _SdkToolCall(call_id, name, parsed, error)
  if raw.strip() == "":
    return _SdkToolCall(call_id, name, {}, None)
  try:
    return _SdkToolCall(call_id, name, _secure_json_parse(raw), None)
  except (ValueError, RecursionError) as e:
    # InvalidToolInputError(JSONParseError(cause)). The cause is V8's SyntaxError message in the TS; Python's parser
    # words it differently (DECISIONS). Arguments nested past Python's recursion limit, which V8 parses, land here too.
    error = f"Invalid input for tool {name}: JSON parsing failed: Text: {raw}.\nError message: {e}"
    return _SdkToolCall(call_id, name, raw, error)


def http_client(base_url: str, headers: dict[str, str]) -> httpx.AsyncClient:
  """The HTTP client every call goes through (tests swap in an httpx.MockTransport)."""
  return httpx.AsyncClient(base_url=base_url, headers=headers, timeout=TIMEOUT_SECONDS)


class ChatCompletionsService:
  def __init__(self, cfg: ResolvedAiConfig, client_factory: Callable[[str, dict[str, str]], httpx.AsyncClient] | None = None) -> None:
    self._cfg = cfg
    self._client_factory = client_factory or http_client
    self._capabilities = capabilities_for(cfg)
    self._claude = cfg.provider == "openrouter"

  @property
  def provider(self) -> AiProvider:
    return self._cfg.provider

  @property
  def capabilities(self) -> AiCapabilities:
    return self._capabilities

  @property
  def base_url(self) -> str:
    return (settings.OPENROUTER_BASE_URL if self._claude else self._cfg.base_url or "").rstrip("/")

  def headers(self) -> dict[str, str]:
    if self._claude:
      headers = {"HTTP-Referer": settings.FRONTEND_BASE_URL, "X-Title": "Fortknox"}
      if settings.OPENROUTER_API_KEY.strip():
        headers["Authorization"] = f"Bearer {settings.OPENROUTER_API_KEY.strip()}"
      return headers
    # Only send a key when one is configured: a keyless local server would reject or ignore an empty Bearer.
    return {"Authorization": f"Bearer {self._cfg.api_key}"} if self._cfg.api_key else {}

  def model_for(self, tier: AiTier) -> str:
    if self._claude:
      # OpenRouter always has a model (the Claude default), so the fallback is unreachable but keeps the type honest.
      return to_provider_model_id(self._cfg.models[tier] or DEFAULT_CLAUDE_MODEL, self._cfg.provider)
    model = self._cfg.models[tier]
    if not model:
      raise ValueError(f'No AI model configured for tier "{tier}" (set AI_MODEL or AI_{tier.upper()}_MODEL)')
    return model

  async def _complete(self, payload: dict[str, Any]) -> dict[str, Any]:
    try:
      async with self._client_factory(self.base_url, self.headers()) as http:
        response = await http.post("/chat/completions", json=payload)
    except httpx.HTTPError as e:
      raise AiRequestError(f"AI request failed: {e}") from e
    if response.status_code >= 400:
      log.warning("ai.bad_status", provider=self.provider, model=payload.get("model"), status=response.status_code, body=response.text[:500])
      raise AiRequestError(f"AI request failed with status {response.status_code}", response.status_code)
    try:
      body = response.json()
    except ValueError as e:
      raise AiOutputError("Completion response was not JSON") from e
    if not isinstance(body, dict):
      raise AiOutputError("Malformed completion response")
    return body

  def _usage_of(self, response: dict[str, Any]) -> AiUsage:
    return usage_of(response) if self._claude else sdk_usage_of(response)

  def _system(self, system: str | None) -> list[dict[str, Any]]:
    return [{"role": "system", "content": system}] if system else []

  async def generate_text(self, req: GenerateTextRequest) -> GenerateTextResult:
    model = self.model_for(req.tier)
    messages = [*self._system(req.system), *messages_for(req.prompt, req.history)]

    # Fast path: one turn, no tools. A text-only model without tool support also lands here and answers from the
    # prompt alone (+ the caller's snapshot).
    if not req.tools or not self._capabilities.tool_use:
      response = await self._complete({"model": model, "max_tokens": req.max_tokens, "messages": messages})
      return GenerateTextResult(text=text_of(response), model=model, usage=self._usage_of(response))

    tools = [_function_tool(t.name, t.description, t.json_schema) for t in req.tools]
    by_name: dict[str, AiToolDef] = {t.name: t for t in req.tools}
    max_steps = req.max_steps if req.max_steps is not None else DEFAULT_MAX_STEPS
    if not self._claude:
      return await self._sdk_tool_loop(model, messages, tools, by_name, max_steps, req.max_tokens)

    # Bounded read-only tool loop (anthropic-family.ts): the model asks for a report, we run it, feed the JSON back,
    # repeat up to max_steps model turns, then answer.
    usage = EMPTY_USAGE

    for _ in range(max_steps):
      response = await self._complete({"model": model, "max_tokens": req.max_tokens, "tools": tools, "messages": messages})
      usage = _add_usage(usage, usage_of(response))
      choice = _choice(response)
      message = choice.get("message") or {}
      calls = message.get("tool_calls") or []
      if choice.get("finish_reason") != "tool_calls" or not calls:
        return GenerateTextResult(text=text_of(response), model=model, usage=usage)

      messages.append({"role": "assistant", "content": message.get("content"), "tool_calls": calls})
      for call in calls:
        function = call.get("function") or {}
        name = function.get("name")
        definition = by_name.get(name) if isinstance(name, str) else None
        try:
          if definition is None:
            content = js_stringify({"error": f"Verktyget {name} är inte tillgängligt."})
          else:
            try:
              args = json.loads(function.get("arguments") or "{}")
            except ValueError:
              args = {}
            out = await definition.execute(args if isinstance(args, dict) else {})
            # A report returns money as Decimal and dates as date/datetime; the TS loop fed back what JSON.stringify
            # made of the Supabase rows.
            content = js_stringify(to_js_value(out))
        except Exception as e:
          content = js_stringify({"error": str(e)})  # err.message: an empty message stays empty
        messages.append({"role": "tool", "tool_call_id": call.get("id"), "content": bound_tool_result(content)})

    # Spent the step budget without a final answer: one more turn that cannot call tools. The tools stay declared:
    # the transcript holds tool calls and results the API must be able to resolve; tool_choice none is the
    # sanctioned "answer in text" knob.
    final = await self._complete({"model": model, "max_tokens": req.max_tokens, "tools": tools, "tool_choice": "none", "messages": messages})
    return GenerateTextResult(text=text_of(final), model=model, usage=_add_usage(usage, usage_of(final)))

  async def _sdk_tool_loop(
    self, model: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]], by_name: dict[str, AiToolDef], max_steps: int, max_tokens: int
  ) -> GenerateTextResult:
    """openai-compatible.ts ran the loop through the AI SDK (ai 6.0.259, @ai-sdk/openai-compatible 2.0.69):
    `generateText({ tools, stopWhen: stepCountIs(maxSteps) })`. This is that loop on the wire:
    - a step is one model call; the tools it asks for run, and the loop goes on while the step asked for tools
      (whatever its finish_reason) and fewer than max_steps steps ran. At most max_steps calls, no forced final turn:
      a budget spent on tool calls returns the last step's (possibly empty) text;
    - the result's text and usage are the final step's (the SDK's `result.text` / `result.usage`);
    - an unknown tool or unparseable arguments is an invalid tool call: not executed, its error message fed back;
    - one tool message per call, in the assistant turn's tool-call order (invalid and executed calls interleaved);
    - a tool that throws feeds back its error message as plain text (getErrorMessage), a result its JSON;
    - the assistant turn is rebuilt the way the provider converts it back (arguments re-serialized from the parsed
      input, content null beside tool calls when empty, reasoning carried as reasoning_content);
    - tool results are fed back whole (no bound_tool_result cap)."""
    step = 0
    while True:
      step += 1
      response = await self._complete({"model": model, "max_tokens": max_tokens, "tools": tools, "messages": messages})
      message = _choice(response).get("message") or {}
      calls = [_sdk_tool_call(call, by_name) for call in message.get("tool_calls") or []]
      if not calls:
        return GenerateTextResult(text=text_of(response), model=model, usage=self._usage_of(response))

      content = message.get("content")
      text = content if isinstance(content, str) else ""
      reasoning = message.get("reasoning_content")
      if reasoning is None:
        reasoning = message.get("reasoning")
      assistant: dict[str, Any] = {"role": "assistant", "content": text or None}
      if isinstance(reasoning, str) and reasoning:
        assistant["reasoning_content"] = reasoning
      assistant["tool_calls"] = [
        {
          "id": c.call_id,
          "type": "function",
          "function": {"name": c.name, "arguments": js_stringify({} if c.error is not None and not isinstance(c.input, dict | list | None) else c.input)},
        }
        for c in calls
      ]
      messages.append(assistant)

      # One tool message per call, in the assistant turn's call order: the SDK collects invalid calls' errors before
      # the executed calls' outputs, but toResponseMessages sorts the tool results back into tool-call order
      # (sortToolResultContentByToolCallOrder).
      outputs: list[tuple[str, str]] = []
      for c in calls:
        if c.error is not None:
          outputs.append((c.call_id, c.error))
          continue
        try:
          out = await by_name[c.name].execute(c.input if c.input is not None else {})
          # `result ?? null`: a string is fed back as text, anything else as its JSON.
          outputs.append((c.call_id, out if isinstance(out, str) else js_stringify(to_js_value(out))))
        except Exception as e:
          outputs.append((c.call_id, str(e)))  # error-text: getErrorMessage(err), the message as is
      messages.extend({"role": "tool", "tool_call_id": call_id, "content": text} for call_id, text in outputs)

      if step == max_steps:  # stepCountIs: steps.length === maxSteps
        return GenerateTextResult(text=text_of(response), model=model, usage=self._usage_of(response))

  async def generate_structured(self, req: GenerateStructuredRequest) -> GenerateStructuredResult:
    model = self.model_for(req.tier)

    if self._capabilities.forced_tool_choice:
      # Forced tool choice is the reliable way to get schema-shaped output from Claude.
      response = await self._complete(
        {
          "model": model,
          "max_tokens": req.max_tokens,
          "messages": [*self._system(req.system), {"role": "user", "content": req.prompt}],
          "tools": [_function_tool(req.schema.name, req.schema.description, req.schema.json_schema)],
          "tool_choice": {"type": "function", "function": {"name": req.schema.name}},
        }
      )
      calls = (_choice(response).get("message") or {}).get("tool_calls") or []
      call = next((c for c in calls if (c.get("function") or {}).get("name") == req.schema.name), None)
      if call is None:
        raise AiOutputError(f'Model answered without the forced tool "{req.schema.name}"')
      return GenerateStructuredResult(value=json_parse(call["function"].get("arguments") or "{}"), model=model, usage=usage_of(response))

    if self._cfg.strict_json:
      response = await self._complete(
        {
          "model": model,
          "max_tokens": req.max_tokens,
          "messages": [*self._system(req.system), {"role": "user", "content": req.prompt}],
          # Output.object({ schema }) carries no name; @ai-sdk/openai-compatible sends `responseFormat.name ?? "response"`.
          "response_format": {"type": "json_schema", "json_schema": {"name": "response", "schema": req.schema.json_schema, "strict": True}},
        }
      )
      return GenerateStructuredResult(value=sdk_output_object(response), model=model, usage=self._usage_of(response))

    # Prose JSON: ask for the shape in the prompt, then pull the first parseable object out of whatever the model
    # wrapped it in.
    described = f" ({req.schema.description})" if req.schema.description else ""
    schema_hint = (
      f"Answer with ONLY a single JSON object{described} matching this JSON Schema, no prose, no markdown fences:\n" + f"{js_stringify(req.schema.json_schema)}"
    )
    response = await self._complete(
      {
        "model": model,
        "max_tokens": req.max_tokens,
        "messages": [{"role": "system", "content": f"{req.system}\n\n{schema_hint}" if req.system else schema_hint}, {"role": "user", "content": req.prompt}],
      }
    )
    return GenerateStructuredResult(value=json_parse(extract_json_object(text_of(response))), model=model, usage=self._usage_of(response))

  async def _build_user_content(self, document: AiDocumentInput, instruction: str) -> tuple[list[dict[str, Any]], int | None] | ExtractionSkipped:
    if isinstance(document, TextDocument):
      return document_content(document, instruction), None
    if not self._capabilities.image_input:
      return ExtractionSkipped(skipped="ai_no_vision")
    if isinstance(document, ImageDocument) or self._capabilities.pdf_native:
      return document_content(document, instruction), None
    raster = await rasterize_pdf(document.data, max_pages=self._cfg.pdf_max_pages)
    if not raster.ok:
      return ExtractionSkipped(skipped="pdf_rasterizer_missing" if raster.reason == "rasterizer_missing" else "pdf_rasterize_failed")
    parts = [{"type": "image_url", "image_url": {"url": _data_url(raster.media_type, page)}} for page in raster.pages]
    return [*parts, {"type": "text", "text": instruction}], raster.page_count

  async def extract_from_document(self, req: ExtractFromDocumentRequest) -> ExtractFromDocumentResult:
    if not self._cfg.configured:
      return ExtractionSkipped(skipped="ai_unconfigured")
    model = self.model_for(req.tier or "extraction")
    built = await self._build_user_content(req.document, req.instruction)
    if isinstance(built, ExtractionSkipped):
      return built
    content, pages_rasterized = built

    # On Claude the system prompt is byte-stable per deploy and a few KB: marking it ephemeral lets the backend reuse
    # the prompt cache on rapid sequential extractions (a user uploading a stack of receipts within minutes).
    system: Any = [{"type": "text", "text": req.system, "cache_control": {"type": "ephemeral"}}] if self._claude else req.system
    messages = [{"role": "system", "content": system}, {"role": "user", "content": content}]
    payload: dict[str, Any] = {"model": model, "max_tokens": req.max_tokens, "messages": messages}
    strict = not self._claude and self._cfg.strict_json and req.json_schema is not None
    if strict:
      # Output.object({ schema }) carries no name; @ai-sdk/openai-compatible sends `responseFormat.name ?? "response"`.
      payload["response_format"] = {"type": "json_schema", "json_schema": {"name": "response", "schema": req.json_schema, "strict": True}}

    response = await self._complete(payload)
    text = text_of(response)
    if strict:
      # JSON.stringify(result.output) runs before the truncated spread, so a strict step that did not finish with
      # 'stop' ('length' included) throws NoOutputGeneratedError here, as in the TS.
      text = js_stringify(sdk_output_object(response))
    return ExtractionOk(
      text=text,
      model=model,
      usage=self._usage_of(response),
      pages_rasterized=pages_rasterized or None,
      truncated=_choice(response).get("finish_reason") == "length",
    )
