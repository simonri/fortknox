# ruff: noqa: E501 (the prompt lines are kept whole, as in the TS)
"""Parties: the model reads a counterpart out of a voucher text that the rules could not anchor (port of
src/lib/parties/ai-name.ts).

name-extract names a company when the text carries a legal form or a country word. Bank memos carry neither: "Hotel at
Booking.com K3667 Kortköp/uttag · Hotell, svenskt boende", "UBER *TRIP HELP.UBER.COM". For those, and only those, one
model call reads the counterpart the way a bookkeeper would. The reading is a fact with source 'model', shown as "läst
ur verifikatet", used as the registry query and never as a hard key: an org number still comes from SCB and a person's
click, a VAT number only when it is written in the text.

Runs on demand (the picker, the review list), not when the queue builds.
"""

import re
from dataclasses import dataclass
from typing import Any, Literal

from api.ai import get_ai_service
from api.ai.config import get_ai_status
from api.ai.types import AiMeter, GenerateStructuredRequest, StructuredSchema
from api.common.zod import js_trim

type Confidence = Literal["high", "medium", "low"]


@dataclass(frozen=True, slots=True)
class AiNameReading:
  # The counterpart as the model reads it, or None when the text names none.
  name: str | None
  # ISO 3166-1 alpha-2 when the text says where the counterpart is.
  country: str | None
  # A VAT number written in the text, if any.
  vat_number: str | None
  confidence: Confidence
  model: str

  def to_dict(self) -> dict[str, Any]:
    """The TS object (camelCase vatNumber), as it is stored in the ai_name fact."""
    return {"name": self.name, "country": self.country, "vatNumber": self.vat_number, "confidence": self.confidence, "model": self.model}


def ai_name_available() -> bool:
  return get_ai_status().configured


SYSTEM = " ".join(
  [
    "You read descriptions of Swedish bookkeeping vouchers (verifikat) and name the counterpart: the company or organisation the money went to or came from.",
    'Answer only from the text. Card memos abbreviate: "UBER *TRIP HELP.UBER.COM" is Uber, "Hotel at Booking.com" is Booking.com, "ANTHROPIC* CLAUDE SUB" is Anthropic.',
    "Leave out payment method words (Kortköp/uttag, Överföring via internet, Bg-bet), references, dates, amounts, account notes and VAT commentary.",
    "Give the name as the company writes it, with its legal form only if the text has it. Do not invent a legal form or an org number.",
    "country: ISO 3166-1 alpha-2 only when the text states or unmistakably implies it (Ireland, (NL), USA, utländsk moms with a named country); otherwise null.",
    "vat_number: only a VAT number written in the text, letters and digits, no spaces; otherwise null.",
    "If the text names no counterpart (a fee, a category, a transfer between own accounts, a salary), answer name null.",
  ]
)

SCHEMA = StructuredSchema(
  name="counterpart_reading",
  description="The counterpart named in the voucher text, or null.",
  json_schema={
    "type": "object",
    "additionalProperties": False,
    "properties": {
      "name": {"type": ["string", "null"]},
      "country": {"type": ["string", "null"]},
      "vat_number": {"type": ["string", "null"]},
      "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
    },
    "required": ["name", "country", "vat_number", "confidence"],
  },
)

AI_NAME_MAX_TEXTS = 3

_COUNTRY = re.compile(r"[A-Z]{2}")
_VAT = re.compile(r"[A-Z]{2}[0-9A-Z]{8,12}")
_NON_ALNUM = re.compile(r"[^0-9A-Za-z]")


class _Invalid(Exception):
  pass


def _utf16_len(s: str) -> int:
  return len(s.encode("utf-16-le", "surrogatepass")) // 2


def _parse_reading(value: Any) -> dict[str, Any]:
  """The Zod `Reading` schema: name must be a 1-120 character string (trimmed) or null, or the whole reading is
  unusable; country and vat_number fall back to null and confidence to 'low' on anything malformed."""
  if not isinstance(value, dict):
    raise _Invalid
  name = value.get("name", ...)
  if name is None:
    parsed_name = None
  elif isinstance(name, str):
    parsed_name = js_trim(name)
    if not 1 <= _utf16_len(parsed_name) <= 120:
      raise _Invalid
  else:
    raise _Invalid

  country_raw = value.get("country")
  country: str | None = None
  if isinstance(country_raw, str):
    candidate = js_trim(country_raw).upper()
    country = candidate if _COUNTRY.fullmatch(candidate) else None

  vat_raw = value.get("vat_number")
  vat: str | None = None
  if isinstance(vat_raw, str):
    candidate = _NON_ALNUM.sub("", js_trim(vat_raw)).upper()
    vat = candidate if _VAT.fullmatch(candidate) else None

  confidence_raw = value.get("confidence")
  confidence: Confidence = confidence_raw if confidence_raw in ("high", "medium", "low") else "low"
  return {"name": parsed_name, "country": country, "vat_number": vat, "confidence": confidence}


async def read_counterpart_name(texts: list[str]) -> AiNameReading | None:
  """One call for one party. None when the deployment has no model or the answer is unusable; the caller then
  searches on the memo as before."""
  distinct = list(dict.fromkeys(t for t in (js_trim(t) for t in texts) if t))[:AI_NAME_MAX_TEXTS]
  if not distinct or not ai_name_available():
    return None
  prompt = "\n".join(["Voucher descriptions for one counterpart:", *(f"{i + 1}. {t}" for i, t in enumerate(distinct))])
  try:
    result = await get_ai_service().generate_structured(
      GenerateStructuredRequest(tier="extraction", meter=AiMeter(feature="party_name"), system=SYSTEM, prompt=prompt, max_tokens=200, schema=SCHEMA)
    )
    parsed = _parse_reading(result.value)
  except Exception:
    return None
  return AiNameReading(name=parsed["name"], country=parsed["country"], vat_number=parsed["vat_number"], confidence=parsed["confidence"], model=result.model)
