"""Job-shaped AI service interface (port of lib/ai/types.ts).

Call sites describe WHAT they need (a text answer, a schema-shaped object, the fields read out of a document)
rather than HOW a backend is spoken to. Both backends speak the OpenAI chat-completions API: OpenRouter (Claude,
the hosted path that replaces Accounted's Bedrock/direct Anthropic family) and any OpenAI-compatible endpoint (the
Swedish inference providers a sovereign self-host points at, or a local model).

Streaming members (the chat loop) are deliberately absent, as in Accounted.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

type AiProviderKind = Literal["openrouter", "openai-compatible"]

# `assistant` is the conversational/default tier, `heavy` the deep-reasoning tier (supplier-invoice review, VAT
# review, bokslut), `extraction` the document-reading tier (a vision model on OpenAI-compatible endpoints; Claude
# reads PDFs natively), and `cheap` the high-volume, low-stakes tier (naming a bank string, yes/no checks).
type AiTier = Literal["assistant", "heavy", "extraction", "cheap"]
AI_TIERS: tuple[AiTier, ...] = ("assistant", "heavy", "extraction", "cheap")

type AiImageMediaType = Literal["image/jpeg", "image/png", "image/webp", "image/gif"]
type AiPdfMode = Literal["native", "rasterize"]
type ExtractionSkipReason = Literal["ai_unconfigured", "ai_no_vision", "pdf_rasterizer_missing", "pdf_rasterize_failed"]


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
  # support ignores them and answers from the prompt alone.
  tools: list[AiToolDef] = field(default_factory=list)
  max_steps: int | None = None


@dataclass(frozen=True, slots=True)
class GenerateTextResult:
  text: str
  model: str
  usage: AiUsage


@dataclass(frozen=True, slots=True)
class StructuredSchema:
  name: str
  # JSON Schema (draft-07 subset) for the expected object. Hand-maintained by the caller.
  json_schema: dict[str, Any]
  description: str | None = None


@dataclass(frozen=True, slots=True)
class GenerateStructuredRequest:
  tier: AiTier
  prompt: str
  max_tokens: int
  schema: StructuredSchema
  meter: AiMeter | None = None
  system: str | None = None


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
