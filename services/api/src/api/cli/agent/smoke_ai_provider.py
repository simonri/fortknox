"""Smoke test of the configured AI backend through the job-shaped service in api.ai (port of scripts/smoke-ai-provider.ts): the
self-hoster's "is AI wired up?" command. It works the same against OpenRouter and any OpenAI-compatible endpoint, because it
only ever talks to get_ai_service().

  0. The resolved status: provider, models per tier, PDF mode, vision, strict JSON and, for rasterized PDFs, whether pdftoppm is
     installed. Exits 1 with the reason when nothing is configured.
  1. A tiny text generation on each distinct tier model.
  2. A schema-shaped answer.
  3. With a file (PDF, JPEG, PNG, WebP, GIF or HTML), document extraction on the exact path an uploaded receipt takes, so a
     missing rasterizer, a text-only model or a refused request shows here rather than as an empty inbox row.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

import typer

from api.common.js_json import js_stringify

_MIME_BY_SUFFIX: Final = {
  ".pdf": "application/pdf",
  ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg",
  ".png": "image/png",
  ".webp": "image/webp",
  ".gif": "image/gif",
  ".html": "text/html",
  ".htm": "text/html",
}

_SKIPPED: Final = {
  "ai_no_vision": "The configured model is declared text-only (FORTKNOX_AI_VISION=false); pick a vision model for FORTKNOX_AI_EXTRACTION_MODEL.",
  "pdf_rasterizer_missing": "Install poppler-utils (pdftoppm) or set FORTKNOX_AI_PDF_MODE=native.",
}


async def _probe_rasterizer() -> str:
  from api.settings import settings

  binary = settings.AI_PDF_RASTERIZER_BIN or "pdftoppm"
  try:
    process = await asyncio.create_subprocess_exec(binary, "-v", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    stdout, stderr = await process.communicate()
  except FileNotFoundError:
    return (
      f"MISSING ({binary} not on PATH: PDFs will be skipped with pdf_rasterizer_missing; install poppler-utils or set "
      + "FORTKNOX_AI_PDF_MODE=native if the endpoint accepts PDF parts)"
    )
  except OSError as e:
    return f"error ({e})"
  output = (stdout + stderr).decode(errors="replace")
  if process.returncode:
    return f"error ({binary} -v exited with {process.returncode}: {output.strip()})"
  return f"found ({next((line.strip() for line in output.splitlines() if line.strip()), 'found')})"


async def _print_status() -> bool:
  """Prints what the settings resolve to; whether AI is configured."""
  from api.ai import get_ai_status, read_ai_config

  def yes(value: bool) -> str:
    return "true" if value else "false"

  status = get_ai_status()
  typer.echo(f"Provider:     {status.provider}")
  if status.provider == "openai-compatible":
    typer.echo(f"Endpoint:     {urlsplit(read_ai_config().base_url or '').netloc or '(FORTKNOX_AI_BASE_URL unset)'}")
  typer.echo(f"Configured:   {'yes' if status.configured else f'NO ({status.reason})'}")
  typer.echo("Models:       " + "  ".join(f"{tier}={status.models[tier] or '-'}" for tier in ("assistant", "heavy", "extraction")))
  typer.echo(f"PDF mode:     {status.pdf_mode}" + (f"  pdftoppm: {await _probe_rasterizer()}" if status.pdf_mode == "rasterize" else ""))
  has = status.capabilities
  typer.echo(f"Capabilities: vision={yes(has.image_input)} pdfNative={yes(has.pdf_native)} strictJson={yes(has.strict_json_schema)}")
  available = "available" if status.assistant_available else "not available on this backend (extraction and single-call AI still run)"
  typer.echo(f"Assistant:    {available}\n")
  if not status.configured:
    typer.echo(
      "No AI credentials found. Set FORTKNOX_OPENROUTER_API_KEY (OpenRouter), or FORTKNOX_AI_BASE_URL + FORTKNOX_AI_API_KEY (OpenAI-compatible endpoint)."
      if status.reason == "no_credentials"
      else "No model id configured. An OpenAI-compatible endpoint has no default: set FORTKNOX_AI_MODEL (and optionally "
      + "FORTKNOX_AI_EXTRACTION_MODEL for a vision model).",
      err=True,
    )
  return status.configured


async def _structured() -> str:
  from api.ai import get_ai_service
  from api.ai.types import GenerateStructuredRequest, StructuredSchema

  result = await get_ai_service().generate_structured(
    GenerateStructuredRequest(
      tier="assistant",
      prompt="Return a Swedish one-word greeting and the ISO 639-1 code of its language.",
      max_tokens=200,
      schema=StructuredSchema(
        name="greeting",
        description="a greeting and its language code",
        json_schema={
          "type": "object",
          "additionalProperties": False,
          "properties": {"greeting": {"type": "string"}, "language": {"type": "string"}},
          "required": ["greeting", "language"],
        },
      ),
    )
  )
  value = result.value
  if not isinstance(value, dict) or not isinstance(value.get("greeting"), str) or not isinstance(value.get("language"), str):
    raise ValueError(f"unexpected shape: {js_stringify(value)[:120]}")
  return js_stringify(value)


async def _extraction(file: Path) -> str:
  from api.supplier_invoices.extract_invoice_fields import extract_invoice_fields

  mime_type = _MIME_BY_SUFFIX.get(file.suffix.lower())
  if not mime_type:
    raise ValueError(f'unsupported extension "{file.suffix}": use pdf, jpg, png, webp, gif or html')
  result = await extract_invoice_fields(buffer=file.read_bytes(), mime_type=mime_type, file_name=file.name)
  if skipped := result.get("skipped"):
    raise ValueError(f"skipped ({skipped}): no model call was made. {_SKIPPED.get(skipped, '')}".rstrip())
  if not result["rawText"]:
    raise ValueError("the model answered but nothing parseable came back (see the warning above)")
  data = result["data"]

  def shown(value: object) -> object:
    return "-" if value is None else value

  invoice = data["invoice"]
  return (
    f'({result["model"]}): supplier="{shown(data["supplier"]["name"])}", date={shown(invoice["invoiceDate"])}, '
    + f"total={shown(data['totals']['total'])} {invoice['currency']}, kind={shown(data.get('documentKind'))}"
  )


async def smoke(file: Path | None) -> int:
  """main(): the exit code."""
  from api.ai import get_ai_service
  from api.ai.types import AiTier, GenerateTextRequest

  if not await _print_status():
    return 1
  service = get_ai_service()
  failures = 0

  async def step(name: str, run: Callable[[], Awaitable[str]]) -> None:
    nonlocal failures
    started = time.monotonic()
    try:
      answer = await run()
    except Exception as e:
      typer.echo(f"  x {name}: {e}", err=True)
      failures += 1
    else:
      typer.echo(f"  ok {name}: {round((time.monotonic() - started) * 1000)}ms: {answer}")

  async def greet(tier: AiTier) -> str:
    result = await service.generate_text(GenerateTextRequest(tier=tier, prompt='Säg "hej" på svenska, ett ord.', max_tokens=32))
    used = result.usage
    tokens = f"{'?' if used.input_tokens is None else used.input_tokens}/{'?' if used.output_tokens is None else used.output_tokens}"
    return f'"{result.text[:40]}"  tokens in/out={tokens}'

  typer.echo("1. Text generation, one call per distinct tier model")
  tiers: dict[str, AiTier] = {}
  for tier in ("assistant", "heavy", "extraction"):
    tiers.setdefault(service.model_for(tier), tier)
  for model, tier in tiers.items():
    await step(f"{tier} ({model})", partial(greet, tier))

  typer.echo("2. Structured output")
  await step("structured", _structured)

  if file:
    typer.echo("3. Document extraction")
    await step("extraction", lambda: _extraction(file))
  else:
    typer.echo("3. Document extraction: skipped (pass a file path to run it)")

  typer.echo()
  if failures:
    typer.echo(f"{failures} step(s) failed.", err=True)
    return 1
  typer.echo("All green.")
  return 0
