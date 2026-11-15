"""Closing services. Stubs for the parts other modules need before closing is ported (PLAN 4.10)."""

from typing import Any

from api.common.port_stub import PortStub


def run_preflight_checks(input_: Any, today_iso: str | None = None) -> Any:
  """The årsredovisning iXBRL preflight: `{ok, issues, errors, ...}` with each issue's `code` and `severity`."""
  raise PortStub("src/lib/bokslut/ixbrl/validate/rules.ts:runPreflightChecks")


def round_ore(x: Any) -> Any:
  """lib/bokslut/rounding.ts: the deprecated re-export of lib/money roundOre (with ORE_TOLERANCE)."""
  raise PortStub("src/lib/bokslut/rounding.ts:roundOre")
