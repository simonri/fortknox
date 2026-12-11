"""Job-shaped AI service interface (port of lib/ai/types.ts).

Call sites describe WHAT they need (a text answer, a schema-shaped object, the fields read out of a document)
rather than HOW a backend is spoken to. Both backends speak the OpenAI chat-completions API: OpenRouter (Claude,
the hosted path that replaces Accounted's Bedrock/direct Anthropic family) and any OpenAI-compatible endpoint (the
Swedish inference providers a sovereign self-host points at, or a local model).

Streaming members (the chat loop) are deliberately absent, as in Accounted: a caller that shows an answer as it is
produced passes `on_progress` to generate_text instead.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from api.common.abort import AbortSignal

type AiProviderKind = Literal["openrouter", "openai-compatible"]

# `assistant` is the conversational/default tier, `heavy` the deep-reasoning tier (supplier-invoice review, VAT
# review, bokslut), `extraction` the document-reading tier (a vision model on OpenAI-compatible endpoints; Claude
# reads PDFs natively), and `cheap` the high-volume, low-stakes tier (naming a bank string, yes/no checks).
type AiTier = Literal["assistant", "heavy", "extraction", "cheap"]
AI_TIERS: tuple[AiTier, ...] = ("assistant", "heavy", "extraction", "cheap")

type AiImageMediaType = Literal["image/jpeg", "image/png", "image/webp", "image/gif"]
type AiPdfMode = Literal["native", "rasterize"]
# ai_switched_off: the company switched AI off (api.ai.meter refuses before the model is called).
type ExtractionSkipReason = Literal["ai_unconfigured", "ai_no_vision", "ai_switched_off", "pdf_rasterizer_missing", "pdf_rasterize_failed"]
type AiEffort = Literal["low", "medium", "high"]


@dataclass(frozen=True, slots=True)
class AiCapabilities:
  # PDF bytes can be sent as a native document part, no rasterization.
  pdf_native: bool
  # Images (and therefore scanned receipts) can be read at all.
  image_input: bool
  tool_use: bool
  # The backend can be forced to answer with one named tool.
  forced_tool_choice: bool
  # The backend enforces a JSON schema on the output (response_format).
  strict_json_schema: bool


@dataclass(frozen=True, slots=True)
class PdfDocument:
  data: bytes
  file_name: str | None = None
  kind: Literal["pdf"] = "pdf"


@dataclass(frozen=True, slots=True)
class ImageDocument:
  data: bytes
  media_type: AiImageMediaType
  kind: Literal["image"] = "image"


@dataclass(frozen=True, slots=True)
class TextDocument:
  """Plain text already extracted by the caller (HTML mail invoices). Works on every model, vision or not."""

  text: str
  kind: Literal["text"] = "text"


type AiDocumentInput = PdfDocument | ImageDocument | TextDocument


@dataclass(frozen=True, slots=True)
class AiUsage:
  input_tokens: int | None = None
  output_tokens: int | None = None
  cache_creation_input_tokens: int | None = None
  cache_read_input_tokens: int | None = None


@dataclass(frozen=True, slots=True)
class AiToolDef:
  """A read-only tool the model may call during a bounded generate_text loop. `execute` returns any
  JSON-serialisable value, fed back to the model as the tool result. Only ever pass READ-only tools: this path has
  no approval-card surface for staged writes."""

  name: str
  description: str
  # JSON Schema (draft-07 subset) for the tool's arguments.
  json_schema: dict[str, Any]
  execute: Callable[[dict[str, Any]], Awaitable[Any]]


@dataclass(frozen=True, slots=True)
class AiChatTurn:
  """One earlier turn of a conversation, text only, sent as a real message turn."""

  role: Literal["user", "assistant"]
  text: str


@dataclass(frozen=True, slots=True)
class AiMeter:
  """Who made a model call and for what, so ai_usage_events can say what each feature and company costs."""

  feature: str
  company_id: str | None = None


@dataclass(frozen=True, slots=True)
class AiTextProgress:
  """Visible answer text, as it is generated."""

  delta: str
  type: Literal["text"] = "text"


@dataclass(frozen=True, slots=True)
class AiToolsProgress:
  """The model turn ended in tool calls. Text received since the last such event was a remark before the calls
  ("Jag hämtar..."), not the answer: the result never contains it, so a caller showing text drops it here."""

  names: list[str]
  type: Literal["tools"] = "tools"


type AiProgressEvent = AiTextProgress | AiToolsProgress


@dataclass(frozen=True, slots=True)
class GenerateTextRequest:
  tier: AiTier
  prompt: str
  max_tokens: int
  meter: AiMeter | None = None
  system: str | None = None
  # Earlier turns, oldest first, placed before `prompt` (which stays the final user message). Callers hand over a
  # clean alternation that starts with a user turn; the services do not repair it.
  history: list[AiChatTurn] = field(default_factory=list)
  # Read-only tools for a bounded tool loop of up to `max_steps` model turns (default 4). A backend without tool
  # support ignores them and answers from the prompt alone. A loop that ends without a text answer (budget spent, or
  # a turn with no visible text) gets one more turn that may not call tools.
  tools: list[AiToolDef] = field(default_factory=list)
  max_steps: int | None = None
  # Ends the call when it fires: every model turn of it is aborted and not retried.
  signal: AbortSignal | None = None
  # Reasoning depth, for a backend that takes one (Claude on OpenRouter). None leaves the model's own default, and
  # the request exactly as it was. Ignored by the other backends.
  effort: AiEffort | None = None
  # Mark the prompt for the backend's prompt cache (Claude on OpenRouter): the tool definitions and the system prompt
  # as one prefix every caller with the same ones shares, and the conversation so far on each turn of a tool loop.
  # False leaves the request exactly as it was. Ignored by the other backends.
  cache_prompt: bool = False
  # Told what happens while the answer is produced, for a caller that shows it as it comes. A backend that cannot
  # stream never calls it: the result is the answer either way, and the caller must not depend on the events.
  on_progress: Callable[[AiProgressEvent], None] | None = None


@dataclass(frozen=True, slots=True)
class GenerateTextResult:
  text: str
  model: str
  usage: AiUsage
  # The last model turn hit the output ceiling (max_tokens): `text` is cut off, or empty when the whole budget went
  # to reasoning. None when the answer ended on its own.
  truncated: Literal[True] | None = None
  # The provider's raw stop reason for the last model turn. Diagnostics (logs) only.
  stop_reason: str | None = None
  # Set when the tool loop had to ask for the answer in a final no-tools turn: 'step_limit' when the step budget ran
  # out, 'no_text' when a turn ended without visible text.
  forced_final: Literal["step_limit", "no_text"] | None = None


@dataclass(frozen=True, slots=True)
class StructuredSchema:
  name: str
  # JSON Schema (draft-07 subset) for the expected object. Hand-maintained by the caller.
  json_schema: dict[str, Any]
  description: str | None = None
  # Grammar-constrained tool input on Claude (strict tool use): the answer follows json_schema, a refusal or a
  # cut-off answer aside. The schema must then stay inside the structured-outputs subset (additionalProperties false
  # on every object, no minimum/maximum or length constraints), or the request is refused. The OpenAI-compatible
  # service ignores it and follows AI_STRICT_JSON.
  strict: bool = False


@dataclass(frozen=True, slots=True)
class GenerateStructuredRequest:
  tier: AiTier
  prompt: str
  max_tokens: int
  schema: StructuredSchema
  meter: AiMeter | None = None
  system: str | None = None
  # Ends the call when it fires: the request is aborted and not retried. A caller that sets none gets the service's
  # own limit (api.ai.call_limit).
  signal: AbortSignal | None = None


@dataclass(frozen=True, slots=True)
class GenerateStructuredResult:
  # The model's object, NOT validated: callers run their own pydantic parse.
  value: Any
  model: str
  usage: AiUsage


@dataclass(frozen=True, slots=True)
class ExtractFromDocumentRequest:
  document: AiDocumentInput
  # Byte-stable system prompt. On OpenRouter it is marked as a prompt-cache breakpoint.
  system: str
  # Trailing user instruction placed after the document part(s).
  instruction: str
  max_tokens: int
  meter: AiMeter | None = None
  # Used only when strict JSON mode is on AND the backend supports it; otherwise the model answers in prose and the
  # caller's JSON extraction + parse do the work (works everywhere).
  json_schema: dict[str, Any] | None = None
  # The extraction tier unless the caller has a cheaper job.
  tier: AiTier | None = None
  # Ends the call when it fires: the request is aborted and not retried. For a caller with a deadline of its own. A
  # caller that sets none gets the service's own limit (api.ai.call_limit).
  signal: AbortSignal | None = None


@dataclass(frozen=True, slots=True)
class ExtractionOk:
  text: str
  model: str
  usage: AiUsage
  pages_rasterized: int | None = None
  # The model stopped at max_tokens (finish_reason 'length'), so `text` is cut mid-answer. Callers that parse it
  # retry with a higher cap instead of treating it as a failed parse.
  truncated: bool = False
  ok: Literal[True] = True


@dataclass(frozen=True, slots=True)
class ExtractionSkipped:
  skipped: ExtractionSkipReason
  ok: Literal[False] = False


type ExtractFromDocumentResult = ExtractionOk | ExtractionSkipped


class AiService(Protocol):
  @property
  def provider(self) -> AiProviderKind: ...

  @property
  def capabilities(self) -> AiCapabilities: ...

  def model_for(self, tier: AiTier) -> str:
    """Provider-form model id for a tier."""
    ...

  async def generate_text(self, req: GenerateTextRequest) -> GenerateTextResult: ...

  async def generate_structured(self, req: GenerateStructuredRequest) -> GenerateStructuredResult: ...

  async def extract_from_document(self, req: ExtractFromDocumentRequest) -> ExtractFromDocumentResult: ...


@dataclass(frozen=True, slots=True)
class AiStatus:
  provider: AiProviderKind
  # Credentials AND (for OpenAI-compatible) a model id are present.
  configured: bool
  reason: Literal["ok", "no_credentials", "no_model"]
  capabilities: AiCapabilities
  models: dict[AiTier, str | None]
  pdf_mode: AiPdfMode
  # Whether the in-app assistant (chat loop) can run: it needs the Claude family (OpenRouter).
  assistant_available: bool
