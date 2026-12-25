"""One job for the model: read a mail and say what document it is. Port of src/lib/receipt-hunt/mail-intelligence.ts
(purchasing.api.05, ported early by purchasing.api.01 for the receipt-hunt routes).

It reads text and returns fields, nothing else: which receipt belongs to which purchase is decided afterwards by the
same deterministic amount-and-merchant matcher that scores every other underlag. Through the AI service's reading
tier, metered as `receipt_hunt_mail`, so a pass over someone's mailbox shows up in what AI costs per company.
"""

import asyncio
import json
import math
import re
from collections.abc import Callable, Sequence
from typing import Annotated, Any, TypedDict

import structlog
from pydantic import BeforeValidator

from api.ai import get_ai_service
from api.ai.call_limit import AiCallTimeoutError, is_run_deadline_cut
from api.ai.config import ai_call_limit_ms
from api.ai.types import AiMeter, GenerateStructuredRequest, StructuredSchema
from api.common.abort import AbortController
from api.common.js_json import js_to_number
from api.common.zod import ZodModel, ZString, min_len, safe_parse, zod_output
from api.expenses.receipt_hunt.select import _js_date_ms

log = structlog.get_logger("receipt-hunt-intelligence")

_TIER = "extraction"
_METER_FEATURE = "receipt_hunt_mail"

# How long one batch may take. This call asks for up to 8 192 tokens of output on the reading tier, 90 to 150 s by this
# repo's own measure of that size, so the service's 120 s default would cut a healthy call. Three minutes fits the slow
# end, or the deployment's own limit when it set a longer one. The press that runs the batches also ends every model
# call at its own stop (with_ai_deadline).
MAIL_EXTRACTION_MIN_LIMIT_MS = 180_000


def mail_extraction_limit_ms() -> int:
  return max(MAIL_EXTRACTION_MIN_LIMIT_MS, ai_call_limit_ms())


def _call_later(delay_ms: float, callback: Callable[[], None]) -> asyncio.TimerHandle:
  """setTimeout (tests swap it for a fake one)."""
  return asyncio.get_running_loop().call_later(delay_ms / 1000, callback)


def _is_ai_call_timeout(error: BaseException) -> bool:
  """A call ended by a time limit of the service's (a run's deadline)."""
  return isinstance(error, AiCallTimeoutError) or getattr(error, "code", None) == "AI_CALL_TIMEOUT"


class MailReceipt(TypedDict):
  messageId: str
  attachmentName: str | None
  vendor: str | None
  date: str | None
  amount: float | None
  currency: str | None


def _json_string_or_value(value: Any) -> Any:
  if not isinstance(value, str):
    return value
  try:
    return json.loads(value)
  except ValueError:
    return value


def _coerce_boolean(value: Any) -> bool:
  if value is None:
    return False
  if isinstance(value, str):
    return value != ""
  if isinstance(value, int | float) and not isinstance(value, bool):
    return value != 0 and value == value
  return bool(value)


def _coerce_nullable_number(value: Any) -> float | None:
  """`z.coerce.number().nullable()`: coerce runs first, so null becomes Number(null) = 0, and NaN is refused."""
  if isinstance(value, bool):
    number = 1.0 if value else 0.0
  elif value is None:
    number = 0.0
  elif isinstance(value, int | float):
    number = float(value)
  elif isinstance(value, str):
    number = js_to_number(value)
  else:
    number = math.nan
  if math.isnan(number):
    raise ValueError("Expected number, received nan")
  return number


class _Document(ZodModel):
  message_id: Annotated[ZString, min_len(1)]
  attachment_name: ZString | None = None
  is_receipt: Annotated[bool, BeforeValidator(_coerce_boolean)] = False
  vendor: ZString | None = None
  date: ZString | None = None
  amount: Annotated[float | None, BeforeValidator(_coerce_nullable_number)] = None
  currency: ZString | None = None


class _ExtractionSchema(ZodModel):
  documents: Annotated[list[_Document], BeforeValidator(_json_string_or_value)] = []


_EXTRACT_TOOL = {
  "type": "object",
  "properties": {
    "documents": {
      "type": "array",
      "items": {
        "type": "object",
        "properties": {
          "message_id": {"type": "string"},
          "attachment_name": {"type": "string", "description": "Exact filename this document is, or null if the mail body is the receipt."},
          "is_receipt": {"type": "boolean", "description": "It is a receipt or an invoice."},
          "vendor": {"type": "string", "description": "Who sold it. Null if unclear."},
          "date": {"type": "string", "description": "Purchase date as YYYY-MM-DD. Null if unclear."},
          "amount": {"type": "number", "description": "Total including VAT. Null if not stated in the text."},
          "currency": {"type": "string", "description": "ISO code, e.g. SEK, USD, EUR."},
        },
        "required": ["message_id", "attachment_name", "is_receipt", "vendor", "date", "amount", "currency"],
      },
    },
  },
  "required": ["documents"],
}

EXTRACT_SYSTEM = """Du läser mejl och rapporterar vilka handlingar de innehåller.

För varje mejl: är det ett kvitto eller en faktura, från vem, för hur mycket
och vilket datum. Du dömer inte om något hör ihop med något annat. Du läser.

Det här är nästan alltid vidarebefordrade mejl, och det avgör hur du läser dem:

- DATUM: använd datumet ur den vidarebefordrade rubriken ("Från: Elgiganten,
  Date: mån 3 aug. 2026"), inte när mejlet skickades vidare. Skillnaden är
  ofta månader. Skriv det som YYYY-MM-DD.
- HANDLARE: samma rubrik namnger den ursprungliga avsändaren. Det är
  handlaren, inte personen som vidarebefordrade.
- BELOPP: bara om det faktiskt står i texten. Står det inte där ligger det i
  den bifogade filen, och då är amount null. Hitta aldrig på ett belopp och
  räkna aldrig om valuta: står det 180,00 EUR rapporterar du 180 och EUR.

Bär mejlet flera handlingar ("Kvitton februari" med fem bilagor), lämna en rad
per bilaga och sätt attachment_name till rätt filnamn. Nämner texten belopp
per kvitto, para ihop dem med filnamnen så gott det går.

Är mejlet inget underlag (nyhetsbrev, reklam, korrespondens, kalender), sätt
is_receipt=false och lämna resten null. Ta hellre med en osäker faktura än
missa ett kvitto: en handling utan matchande belopp faller bort av sig själv
senare."""


def _clean_date(value: str | None) -> str | None:
  """ISO date or nothing: a malformed date must not become a matching signal."""
  if not value:
    return None
  match = re.match(r"^(\d{4})-(\d{2})-(\d{2})", value)
  if not match:
    return None
  iso = match.group(0)
  return None if math.isnan(_js_date_ms(iso)) else iso


async def extract_mail_documents(candidates: Sequence[dict[str, Any]], company_id: str | None = None) -> list[MailReceipt]:
  """Read a batch of mails (one call) and report the documents in them. Ids and filenames must be ones we supplied;
  a failed call or reply fetches nothing this run."""
  if len(candidates) == 0:
    return []
  known = {c["messageId"] for c in candidates}
  attachments_by_message = {c["messageId"]: set(c.get("attachmentNames") or []) for c in candidates}
  payload = {
    "emails": [
      {
        "message_id": c["messageId"],
        "subject": c.get("subject"),
        "from": c.get("from"),
        "forwarded_at": c.get("receivedAt"),
        "attachments": c.get("attachmentNames") or [],
        "body": c.get("bodyText"),
      }
      for c in candidates
    ]
  }
  limit = AbortController()
  timer = _call_later(mail_extraction_limit_ms(), limit.abort)
  try:
    result = await get_ai_service().generate_structured(
      GenerateStructuredRequest(
        signal=limit.signal,
        tier=_TIER,
        meter=AiMeter(feature=_METER_FEATURE, company_id=company_id),
        system=EXTRACT_SYSTEM,
        prompt=json.dumps(payload, indent=1, ensure_ascii=False),
        max_tokens=8192,
        schema=StructuredSchema(name="documents_in_mail", description="Return the result in this exact shape.", json_schema=_EXTRACT_TOOL),
      )
    )
    parsed = safe_parse(_ExtractionSchema, result.value)
    if not parsed.success:
      raise ValueError(str(parsed.error))
    out: list[MailReceipt] = []
    for d in zod_output(parsed.data)["documents"]:
      if not d["is_receipt"]:
        continue
      if d["message_id"] not in known:
        continue
      available = attachments_by_message.get(d["message_id"], set())
      if d["attachment_name"] and d["attachment_name"] not in available:
        continue
      # No filename on a mail carrying several files is a shrug, not an answer.
      if not d["attachment_name"] and len(available) > 1:
        continue
      amount = d["amount"]
      out.append(
        {
          "messageId": d["message_id"],
          "attachmentName": d["attachment_name"],
          "vendor": (d["vendor"] or "").strip() or None,
          "date": _clean_date(d["date"]),
          # A non-positive total is a misread, not a free receipt.
          "amount": amount if amount is not None and amount > 0 else None,
          "currency": (d["currency"] or "").strip().upper() or None,
        }
      )
    log.info("mail extraction", mails=len(candidates), documents=len(out), withAmount=sum(1 for r in out if r["amount"] is not None))
    return out
  except Exception as error:
    fields = {"mails": len(candidates), "companyId": company_id, "error": str(error)}
    if limit.signal.aborted or (_is_ai_call_timeout(error) and not is_run_deadline_cut(error)):
      # The batch's own time ran out. The same mails are sent again next press and would be cut again, so nothing is ever
      # fetched for this company until someone looks: an error, not one more failed run.
      log.error("mail extraction ran out of time, fetching nothing this run", **fields)  # noqa: TRY400 -- the TS logged the message only
    elif _is_ai_call_timeout(error):
      # The press's own time ran out first: the next press starts with a whole budget.
      log.warning("mail extraction stopped at the end of the press, the rest waits for the next one", **fields)
    else:
      log.warning("mail extraction failed, fetching nothing this run", **fields)
    return []
  finally:
    timer.cancel()
