"""The pairs the arithmetic cannot settle: port of src/lib/receipt-hunt/adjudicate.ts (purchasing.api.04, ported early
by purchasing.api.01 for the receipt-hunt routes).

The weighted formula keeps the clear cases (free, reproducible, it cannot invent a merchant); only the uncertain band
is sent here. The question is a yes or no with a reason, never a score: verbalised confidence is badly calibrated,
judging concrete evidence and explaining the judgement is not. Nothing here books anything: an accepted pair becomes
the same proposal a human approves, carrying the reason.

The TS called the Claude messages API with a forced tool on its own model (RECEIPT_HUNT_MODEL_ID). Here the same
forced tool goes through the raw chat-completions client (api.ai.provider.create_ai_client, OpenRouter), on the
same model setting.
"""

import json
from collections.abc import Sequence
from typing import Annotated, Any, TypedDict

import structlog
from pydantic import BeforeValidator

from api.ai.config import DEFAULT_READING_CLAUDE_MODEL, resolve_tier_model
from api.ai.provider import create_ai_client, to_provider_model_id
from api.common.zod import ZodModel, ZString, max_len, min_len, safe_parse, zod_output
from api.settings import settings

log = structlog.get_logger("receipt-hunt-adjudicate")


def _model() -> str:
  """The reading tier, like mail_intelligence; RECEIPT_HUNT_MODEL_ID still pins it."""
  return to_provider_model_id(settings.RECEIPT_HUNT_MODEL_ID or resolve_tier_model("extraction") or DEFAULT_READING_CLAUDE_MODEL)


class UncertainPair(TypedDict):
  key: str
  purchase: dict[str, Any]
  receipt: dict[str, Any]
  confidence: float
  matchReasons: list[str]


class Verdict(TypedDict):
  key: str
  accept: bool
  reason: str


def _json_string_or_value(value: Any) -> Any:
  """`z.preprocess`: an array that arrived as a JSON string (a serialisation quirk of forced tool use) is parsed."""
  if not isinstance(value, str):
    return value
  try:
    return json.loads(value)
  except ValueError:
    return value


def _coerce_boolean(value: Any) -> bool:
  """`z.coerce.boolean()`: JS truthiness."""
  if isinstance(value, str):
    return value != ""
  if isinstance(value, int | float) and not isinstance(value, bool):
    return value != 0 and value == value
  return bool(value)


class _Verdict(ZodModel):
  key: Annotated[ZString, min_len(1)]
  accept: Annotated[bool, BeforeValidator(_coerce_boolean)]
  reason: Annotated[ZString, min_len(1), max_len(300)]


class _VerdictSchema(ZodModel):
  verdicts: Annotated[list[_Verdict], BeforeValidator(_json_string_or_value)] = []


_TOOL = {
  "type": "object",
  "properties": {
    "verdicts": {
      "type": "array",
      "items": {
        "type": "object",
        "properties": {
          "key": {"type": "string", "description": "The pair key exactly as given."},
          "accept": {"type": "boolean", "description": "True only if this document is the underlag for this purchase."},
          "reason": {"type": "string", "description": "One short sentence, in Swedish."},
        },
        "required": ["key", "accept", "reason"],
      },
    },
  },
  "required": ["verdicts"],
}

SYSTEM = """Du avgör om en handling hör till ett visst köp.

Du får par som en beräkning inte kunde avgöra själv. För varje par: är den här
handlingen underlaget för det här köpet? Svara ja eller nej och säg varför.

Det här gör paren svåra, och inget av det är i sig skäl att säga nej:

- Datumen glider. Ett kortköp bokförs hos banken dagar efter att det gjordes,
  utrikes gärna en vecka, och ett vidarebefordrat kvitto bär köpets datum medan
  kontoutdraget bär bokföringsdagen.
- Beloppen kan skilja någon procent när kvittot är i annan valuta. Banken drog
  ett omräknat belopp till sin egen kurs; vi har räknat om till Riksbankens.
  Ett par procents skillnad är växelkursen, inte olika belopp.
- Bankens text är inte ett handlarnamn. Den är avhuggen och innehåller
  betalvägar: "ANTHROPIC* CLAUDE SUB" och "Anthropic, PBC" är samma leverantör.

Säg nej när något faktiskt talar emot: fel storleksordning på beloppet, en
handling som avser en annan period, eller en handlare som inte rimligen är
samma. Säg nej också när du helt enkelt inte kan avgöra det: en människa läser
ditt skäl och ett vagt ja kostar mer än ett ärligt nej.

Beräkningens poäng och skäl finns med som bakgrund. Den har redan vägt in
belopp, handlare och datum, så håll dig inte till den: du ser saker den inte
kan väga.

reason: en kort mening på svenska om varför paret hör ihop eller inte."""


def _payload(pairs: Sequence[UncertainPair]) -> dict[str, Any]:
  return {
    "pairs": [
      {
        "key": p["key"],
        "kop": {"text": p["purchase"]["description"], "belopp": p["purchase"]["amount"], "valuta": p["purchase"]["currency"], "datum": p["purchase"]["date"]},
        "handling": {
          "leverantor": p["receipt"].get("vendor"),
          "belopp": p["receipt"].get("total"),
          "valuta": p["receipt"].get("currency"),
          "belopp_i_kronor": p["receipt"].get("sekTotal"),
          "datum": p["receipt"].get("date"),
          "fil": p["receipt"].get("fileName"),
        },
        "berakningen_sa": {"poang": p["confidence"], "skal": p["matchReasons"]},
      }
      for p in pairs
    ]
  }


async def _ask(payload: dict[str, Any]) -> Any:
  """One forced-tool call; the tool's arguments (not yet validated)."""
  client = create_ai_client()
  body = {
    "model": _model(),
    "max_tokens": 4096,
    "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": json.dumps(payload, indent=1, ensure_ascii=False)}],
    "tools": [{"type": "function", "function": {"name": "verdicts", "description": "Return the result in this exact shape.", "parameters": _TOOL}}],
    "tool_choice": {"type": "function", "function": {"name": "verdicts"}},
  }
  async with client.http() as http:
    response = await http.post("/chat/completions", json=body)
  response.raise_for_status()
  choices = response.json().get("choices") or []
  calls = ((choices[0] if choices else {}).get("message") or {}).get("tool_calls") or []
  call = next((c for c in calls if (c.get("function") or {}).get("name") == "verdicts"), None)
  if call is None:
    raise RuntimeError("model did not use the tool")
  return json.loads(call["function"].get("arguments") or "{}")


async def adjudicate(pairs: Sequence[UncertainPair]) -> list[Verdict]:
  """Settle the pairs the formula could not, in one call for the batch. Only the pairs given, only accepted ones, each
  once; a failed call accepts nothing, which leaves the run where the arithmetic left it."""
  if len(pairs) == 0:
    return []
  known = {p["key"] for p in pairs}
  try:
    raw = await _ask(_payload(pairs))
    parsed = safe_parse(_VerdictSchema, raw)
    if not parsed.success:
      raise ValueError(str(parsed.error))
    verdicts = zod_output(parsed.data)["verdicts"]
    seen: set[str] = set()
    out: list[Verdict] = []
    for v in verdicts:
      # A key we never sent would attach a document to a purchase nobody weighed.
      if v["key"] not in known or v["key"] in seen:
        continue
      seen.add(v["key"])
      if not v["accept"]:
        continue
      out.append({"key": v["key"], "accept": True, "reason": v["reason"]})
    log.info("adjudicated uncertain pairs", asked=len(pairs), accepted=len(out))
    return out
  except Exception as error:
    log.warning("adjudication failed, proposing none of the uncertain pairs", pairs=len(pairs), error=str(error))
    return []
