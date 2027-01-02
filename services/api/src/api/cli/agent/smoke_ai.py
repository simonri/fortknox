"""Smoke test of the assistant's Claude client against the real API (port of scripts/smoke-ai.ts). smoke_ai_provider covers
what api.ai sends; this sends what the chat loop sends through the Messages API, so a credential or parameter problem shows
here rather than in front of a user:

  1.  A plain question to both agent model ids.
  2a. A streamed turn with a tool.
  2b. Adaptive thinking, an effort level and a cached system prompt. One turn cannot falsify both: a question that needs a tool
      is answered by calling it, and adaptive thinking rightly declines to reason about that.
  3.  Document extraction end to end, when given a file.
"""

import time
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path
from typing import Any, Final

import typer

from api.agent.composer import client as claude
from api.common.zod import js_length

_MIME_BY_SUFFIX: Final = {
  ".pdf": "application/pdf",
  ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg",
  ".png": "image/png",
  ".webp": "image/webp",
  ".gif": "image/gif",
}

_BALANCE_TOOL: Final = {
  "name": "get_account_balance",
  "description": "Hämtar saldot för ett BAS-konto i innevarande räkenskapsår.",
  "input_schema": {
    "type": "object",
    "properties": {"account": {"type": "string", "description": "BAS-kontonummer, till exempel 1930."}},
    "required": ["account"],
  },
}

# Several dependent steps (reverse charge, a partial deduction, which boxes move): adaptive thinking skips reasoning it does not
# need, so an easy question cannot tell "declined to think" from "parameter ignored".
_QUESTION: Final = (
  "Ett svenskt momsregistrerat bolag köper en konsulttjänst från Tyskland för 10 000 kr. "
  + "Bolaget har blandad verksamhet med 60 procent avdragsrätt. Hur bokförs affären, "
  + "och vilka rutor i momsdeklarationen påverkas?"
)

# Past the 1024 tokens a cached prefix must have: below it the API caches nothing and reports no error.
_FILLER: Final = "Svara alltid på svenska och hänvisa till BAS-konton med nummer. " * 120


def _blocks(message: dict[str, Any], kind: str) -> list[dict[str, Any]]:
  return [block for block in message["content"] if block["type"] == kind]


async def _ping(model: str) -> str:
  message = await claude.get_anthropic().stream(
    {"model": model, "max_tokens": 10, "messages": [{"role": "user", "content": 'Säg "hej" på svenska.'}]},
    on_text=lambda _text: None,
    on_event=lambda _event: None,
  )
  return f'"{"".join(block["text"] for block in _blocks(message, "text")).strip()}"'


async def _streaming_with_tool(warnings: list[str]) -> str:
  deltas: list[str] = []
  message = await claude.get_anthropic().stream(
    {
      "model": claude.SONNET_MODEL,
      "max_tokens": claude.MAX_TOKENS_DEEP,
      "system": "Du är en svensk redovisningsassistent. Använd verktyget när du behöver ett kontosaldo.",
      "tools": [_BALANCE_TOOL],
      "messages": [{"role": "user", "content": "Vad är saldot på konto 1930?"}],
    },
    on_text=deltas.append,
    on_event=lambda _event: None,
  )
  tool_use = len(_blocks(message, "tool_use"))
  if not tool_use:
    warnings.append("inget tool_use-block, verktyget kan ha ignorerats")
  return f"stop={message['stop_reason']}, textdeltan={len(deltas)}, tool_use={tool_use}"


async def _thinking_turn(warnings: list[str]) -> str:
  usage: dict[str, int] = {}

  def count(event: dict[str, Any]) -> None:
    # Cumulative: the last event that names a counter holds, as in the SDK's finalMessage().
    given = event["message"].get("usage") if event["type"] == "message_start" else event.get("usage")
    usage.update({name: value for name, value in (given or {}).items() if isinstance(value, int)})

  message = await claude.get_anthropic().stream(
    {
      "model": claude.SONNET_MODEL,
      "max_tokens": claude.MAX_TOKENS_DEEP,
      "thinking": {"type": "adaptive", "display": "summarized"},
      "output_config": {"effort": claude.EFFORT_DEEP},
      "system": [
        {"type": "text", "text": f"Du är en svensk redovisningsassistent. {_FILLER}", "cache_control": {"type": "ephemeral", "ttl": "1h"}},
      ],
      "messages": [{"role": "user", "content": _QUESTION}],
    },
    on_text=lambda _text: None,
    on_event=count,
  )
  thinking = _blocks(message, "thinking")
  characters = sum(js_length(block.get("thinking") or "") for block in thinking)
  written, read = usage.get("cache_creation_input_tokens", 0), usage.get("cache_read_input_tokens", 0)
  if not thinking:
    warnings.append('inget thinking-block pa en fraga som kraver flera steg. Chattens "Tankte…"-block skulle da aldrig fyllas.')
  elif not characters:
    warnings.append('thinking-block utan text, sa display:"summarized" slog inte igenom.')
  if not written and not read:
    warnings.append("ingenting cachat trots prefix over minimigransen")
  return f"stop={message['stop_reason']}, thinking-block={len(thinking)}, thinking-tecken={characters}, cache write/read={written}/{read}"


async def _extraction(file: Path) -> str:
  from api.supplier_invoices.extract_invoice_fields import extract_invoice_fields

  mime_type = _MIME_BY_SUFFIX.get(file.suffix.lower())
  if not mime_type:
    raise ValueError(f"okänd filändelse för {file}, stöds: {', '.join(_MIME_BY_SUFFIX)}")
  result = await extract_invoice_fields(buffer=file.read_bytes(), mime_type=mime_type, file_name=file.name)
  # extract_invoice_fields never raises: without a text the call was skipped or the reply did not parse.
  if not result["rawText"]:
    raise ValueError("tomt resultat (nycklar saknas, filtyp stöds inte, eller JSON-parsen föll)")
  data = result["data"]

  def shown(value: object) -> object:
    return "-" if value is None else value

  invoice = data["invoice"]
  return (
    f'leverantör="{shown(data["supplier"]["name"])}", nummer={shown(invoice["invoiceNumber"])}, '
    + f"datum={shown(invoice['invoiceDate'])}, typ={shown(data.get('documentKind'))}"
  )


async def smoke(file: Path | None) -> int:
  """main(): the exit code."""
  from api.ai.provider import ai_credential_prefix, has_ai_credentials, resolve_ai_provider

  has_credentials = has_ai_credentials()
  typer.echo(f"Leverantör:   {resolve_ai_provider()}")
  typer.echo(f"Nyckel:       {f'{ai_credential_prefix() or ""}…' if has_credentials else 'SAKNAS'}")
  typer.echo(f"Modeller:     {claude.SONNET_MODEL} / {claude.OPUS_MODEL}")
  if not has_credentials:
    typer.echo("\nInga synliga nycklar. Sätt FORTKNOX_OPENROUTER_API_KEY.", err=True)
    return 1

  failures = 0

  async def step(name: str, run: Callable[[], Awaitable[str]], warnings: list[str] | None = None) -> None:
    nonlocal failures
    started = time.monotonic()
    try:
      answer = await run()
    except Exception as e:
      typer.echo(f"  x {name}: {e}", err=True)
      failures += 1
      return
    typer.echo(f"  ok {name}: {round((time.monotonic() - started) * 1000)}ms: {answer}")
    for warning in warnings or []:
      typer.echo(f"     varning: {warning}", err=True)

  typer.echo("\n1. Enkla anrop, båda modellerna")
  for model in dict.fromkeys((claude.SONNET_MODEL, claude.OPUS_MODEL)):
    await step(model, partial(_ping, model))

  typer.echo("\n2a. Streaming med verktyg")
  tool_warnings: list[str] = []
  await step("verktyg+streaming", partial(_streaming_with_tool, tool_warnings), tool_warnings)

  typer.echo("\n2b. Adaptive thinking, effort och prompt-cache")
  thinking_warnings: list[str] = []
  await step("thinking+cache", partial(_thinking_turn, thinking_warnings), thinking_warnings)

  typer.echo("\n3. Dokumenttolkning")
  if file:
    await step("extraction", partial(_extraction, file))
  else:
    typer.echo(" - skipping, no file given (python -m api.cli agent smoke-ai <file>)")

  typer.echo(f"\n{failures} steg föll." if failures else "\nAllt grönt.")
  return 1 if failures else 0
