"""ledger's scripts (ledger.script.01): the generators behind the BAS number list and the iXBRL taxonomy registry."""

from pathlib import Path
from typing import Annotated

import typer

from api.cli.ledger import bas_account_numbers, taxonomy_registry

app = typer.Typer(no_args_is_help=True, help="Ledger generators (BAS account numbers, iXBRL taxonomy registry).")


@app.command("generate-bas-account-numbers")
def generate_bas_account_numbers(
  check: Annotated[bool, typer.Option("--check", help="Exit 1 if the committed file is stale.")] = False,
) -> None:
  """Regenerate apps/web/src/lib/bookkeeping/bas-account-numbers.ts from the BAS chart."""
  if check:
    if not bas_account_numbers.is_current():
      typer.echo(
        f"{bas_account_numbers.OUT_LABEL} is stale: run {bas_account_numbers.COMMAND}",
        err=True,
      )
      raise typer.Exit(1)
    typer.echo("bas-account-numbers.ts is up to date")
    return
  bas_account_numbers.write()
  typer.echo(f"wrote {bas_account_numbers.OUT}")


@app.command("generate-taxonomy-registry")
def generate_taxonomy_registry(
  check: Annotated[bool, typer.Option("--check", help="Exit 1 if a committed registry is stale.")] = False,
  out_dir: Annotated[Path, typer.Option("--out-dir", help="Directory of the registries.")] = taxonomy_registry.OUT_DIR,
) -> None:
  """Generate the iXBRL taxonomy concept registries from the official taxonomy material."""
  if check:
    stale = taxonomy_registry.stale_registries(out_dir)
    for out in stale:
      typer.echo(
        f"Taxonomy registry is stale: {out} does not match its taxonomy source.\nRun: uv run python -m api.cli ledger generate-taxonomy-registry",
        err=True,
      )
    if stale:
      raise typer.Exit(1)
    typer.echo("Taxonomy registries are up to date.")
    return
  for out, concepts, tuples in taxonomy_registry.write(out_dir):
    typer.echo(f"Wrote {out} ({concepts} concepts, {tuples} tuples)")
