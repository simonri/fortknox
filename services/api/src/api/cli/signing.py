"""corporate's script (corporate.script.01): scripts/smoke-signing-seal.ts.

  uv run python -m api.cli signing smoke-seal <out.pdf>            # seals a one-page sample
  uv run python -m api.cli signing smoke-seal <out.pdf> <in.pdf>   # seals that PDF
  uv run python -m api.cli signing smoke-seal <out.pdf> --env /path/to/seal.env

First live seal with the configured seal certificate (api.signing.pades_seal, FORTKNOX_SIGNING_SEAL_*). Tests seal with a
throwaway certificate and a timestamp authority of their own; they cannot tell whether the real certificate file opens,
whether its chain and revocation answers can be fetched, or whether the timestamp authorities answer. smoke-seal seals one
PDF exactly as a completed signing is sealed and writes it out, so switching the seal on is one command and one look in a
validator instead of a customer's document.

It reads only the three FORTKNOX_SIGNING_SEAL_* values, touches no database, and sends nothing but hashes (to the timestamp
authorities) and certificate serial numbers (to the issuer's revocation service).

Then check the file it wrote:
  - open it in Adobe Acrobat Reader: the signature panel should say the seal is valid, with a timestamp, and "LTV enabled";
  - or drop it on a PAdES validator and expect baseline B-LTA.
"""

import asyncio
import time
from pathlib import Path
from typing import Annotated

import typer

app = typer.Typer(no_args_is_help=True, help="Document signing tools (the electronic seal's smoke test).")

SEAL_SETTINGS = ("SIGNING_SEAL_P12_BASE64", "SIGNING_SEAL_P12_PASSWORD", "SIGNING_SEAL_TSA_URLS")


@app.callback()
def _group() -> None:
  """Document signing tools (the electronic seal's smoke test)."""


def _fail(message: str) -> typer.Exit:
  typer.echo(message, err=True)
  return typer.Exit(1)


def seal_settings_of(env_file: Path) -> dict[str, str | None]:
  """The seal settings of a settings file and of nothing else, so a file missing one cannot borrow it from the shell."""
  from pydantic_settings import DotEnvSettingsSource

  from api.settings import Settings

  values = DotEnvSettingsSource(Settings, env_file=env_file)()
  return {name: values.get(name) for name in SEAL_SETTINGS}


def sample_pdf() -> bytes:
  from weasyprint import Attachment

  from api.common.pdf.render import lay_out_html

  html = "<style>@page { size: A4; margin: 56pt } p { font: 14pt Helvetica, sans-serif }</style><p>Provdokument: kontroll av forseglingen</p>"
  return lay_out_html(html).write_pdf(attachments=[Attachment(string='{"sample":true}', name="signeringsbevis.json")])


async def _smoke(out: Path, source: Path | None, env: dict[str, str | None] | None) -> None:
  import structlog

  from api.common.switches.signing_seal import signing_seal_config
  from api.signing.pades_seal import load_signing_seal

  config = signing_seal_config(env)
  if config["state"] == "off":
    first, second, third = (f"FORTKNOX_{name}" for name in SEAL_SETTINGS)
    raise _fail(f"No seal is configured: {first}, {second} and {third} are all unset.")
  if config["state"] == "incomplete":
    raise _fail(f"The seal is half configured. Missing: {', '.join(f'FORTKNOX_{name}' for name in config['missing'])}")
  seal = await load_signing_seal(structlog.get_logger("smoke.signing-seal"), env)
  if seal is None:
    raise RuntimeError("The seal did not load")
  typer.echo(f"Certificate: {seal.certificate.subject}")
  typer.echo(f"Issued by:   {seal.certificate.issuer}")
  typer.echo(f"Valid:       {seal.certificate.valid_from} to {seal.certificate.valid_to}")
  typer.echo(f"Timestamps:  {', '.join(config['timestampUrls'])}")

  pdf = source.read_bytes() if source else sample_pdf()
  started = time.monotonic()
  sealed = await seal.apply(pdf)
  out.write_bytes(sealed)
  typer.echo(f"Sealed in {round((time.monotonic() - started) * 1000)} ms: {len(pdf)} bytes in, {len(sealed)} bytes out.")
  typer.echo(f"Wrote {out}. Open it in a PDF reader or a PAdES validator; a warning above means the file leans on its timestamp alone.")


@app.command("smoke-seal")
def smoke_seal_command(
  out: Annotated[Path, typer.Argument(metavar="OUT.PDF", help="Where the sealed file is written.")],
  source: Annotated[Path | None, typer.Argument(metavar="[IN.PDF]", help="The PDF to seal; a one-page sample when left out.")] = None,
  env: Annotated[Path | None, typer.Option("--env", envvar="ENV_FILE", help="Settings file: the only source of the FORTKNOX_SIGNING_SEAL_* values.")] = None,
) -> None:
  """Seal one PDF with the configured certificate, exactly as a completed signing is sealed."""
  values = None
  if env:
    try:
      env.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
      raise _fail(f"Cannot read {env}: {e}") from e
    values = seal_settings_of(env)
  try:
    asyncio.run(_smoke(out, source, values))
  except typer.Exit:
    raise
  except Exception as e:
    raise _fail(f"{type(e).__name__}: {e}") from e
