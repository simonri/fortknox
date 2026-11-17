"""Fortknox command line: Accounted's scripts/*.ts as Typer commands (PLAN §4, script layer).

  uv run python -m api.cli --help                  # from services/api
  uv run python -m api.cli ledger generate-taxonomy-registry --check

Each submodule (or subpackage) of api.cli that defines `app: typer.Typer` becomes a command group named after it
(underscores to dashes), so modules add commands without editing a shared registry.
"""

import importlib
import pkgutil

import typer

app = typer.Typer(no_args_is_help=True, help="Fortknox command line tools.")

_registered = False


def _register_groups() -> None:
  global _registered
  if _registered:
    return
  _registered = True
  for info in sorted(pkgutil.iter_modules(__path__), key=lambda m: m.name):
    if info.name.startswith("_"):
      continue
    module = importlib.import_module(f"{__name__}.{info.name}")
    group = getattr(module, "app", None)
    if isinstance(group, typer.Typer):
      app.add_typer(group, name=info.name.replace("_", "-"))


def main() -> None:
  _register_groups()
  app()
