"""company_lookup's script (company_lookup.script.01): scripts/scb/discover.ts.

  uv run python -m api.cli scb discover [--org 5560125790] [--env <file>]

Prints what SCB's current API exposes on the Je layout: the variable list, the category code tables, and one company
looked up by org number, so the names in api.parties.scb.client are checked against the live API. Uses the client
certificate in FORTKNOX_SCB_API_CERT_PFX_BASE64 and FORTKNOX_SCB_API_CERT_PASSWORD; `--env` names a Fortknox settings
file (the process environment wins over it, as with dotenv). Read-only against SCB; never touches the database.
"""

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

import typer

if TYPE_CHECKING:
  from api.parties.scb.client import ScbClient
  from api.parties.scb.config import ScbConfig

app = typer.Typer(no_args_is_help=True, help="SCB:s företagsregister (the SokPaVar API).")


# Click runs a callback-less group with one command as that command; the callback keeps `scb <command>`.
@app.callback()
def _scb() -> None:
  pass


def _config(env: str | None) -> "ScbConfig":
  from api.parties.scb.config import scb_config_from_env

  if not env:
    return scb_config_from_env()
  from api.settings import Settings

  target = Settings(_env_file=Path(env))  # type: ignore[call-arg]
  return scb_config_from_env(
    {
      "SCB_API_CERT_PFX_BASE64": target.SCB_API_CERT_PFX_BASE64,
      "SCB_API_CERT_PASSWORD": target.SCB_API_CERT_PASSWORD,
      "SCB_API_BASE_URL": target.SCB_API_BASE_URL,
    }
  )


async def _discover(client: "ScbClient", org: str) -> None:
  from api.common.js_error import error_message, js_slice
  from api.reports.archive_folder import js_stringify_pretty

  async def company() -> dict[str, Any]:
    result = await client.lookup_by_org_number(org)
    return {
      "found": result.found,
      "peOrgNr": result.pe_org_nr,
      "row": result.row,
      "facts": [fact.to_dict() for fact in result.facts],
      "fetchedAt": result.fetched_at,
    }

  steps: list[tuple[str, str, Callable[[], Awaitable[Any]]]] = [
    ("Variabler (Je)", "Variabler", client.variables),
    ("KategorierMedKodtabeller (Je)", "Kategorier", client.categories),
    (f"HamtaForetag {org}", "HamtaForetag", company),
  ]
  for label, name, fetch in steps:
    try:
      typer.echo(f"\n=== {label}\n{js_slice(js_stringify_pretty(await fetch()), 12000)}")
    except Exception as e:
      typer.echo(f"{name} failed: {error_message(e)}", err=True)


@app.command("discover")
def discover_command(
  org: Annotated[str, typer.Option("--org", help="The organisationsnummer to look up (a legal person's).")] = "5560125790",
  env: Annotated[str | None, typer.Option("--env", help="A Fortknox settings file with the SCB certificate.")] = None,
) -> None:
  """Print SCB's variables, its category code tables and one company. A failing step is reported and the rest still run."""
  from api.parties.scb.client import create_scb_client

  try:
    client = create_scb_client(_config(env))
  except Exception as e:
    typer.echo(str(e), err=True)
    raise typer.Exit(1) from e
  asyncio.run(_discover(client, org))
