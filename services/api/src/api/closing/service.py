"""Closing services. Stubs for the parts other modules need before closing is ported (PLAN 4.10)."""

from typing import Any

from api.common.port_stub import PortStub


def run_preflight_checks(input_: Any, today_iso: str | None = None) -> Any:
  """The årsredovisning iXBRL preflight: `{ok, issues, errors, ...}` with each issue's `code` and `severity`."""
  raise PortStub("src/lib/bokslut/ixbrl/validate/rules.ts:runPreflightChecks")


def round_ore(x: Any) -> Any:
  """lib/bokslut/rounding.ts: the deprecated re-export of lib/money roundOre (with ORE_TOLERANCE)."""
  raise PortStub("src/lib/bokslut/rounding.ts:roundOre")


def calculate_egenavgifter(input_: dict[str, Any]) -> dict[str, Any]:
  """The enskild firma schablonavdrag for egenavgifter (NE R43): `{ne_ruta, amount, computation}`. `input_` keys are
  the TS EgenavgifterInput's in snake_case (surplus_before_egenavgifter, prior_year_schablonavdrag, ...)."""
  raise PortStub("src/lib/bokslut/enskild-firma/egenavgifter-calculator.ts:calculateEgenavgifter")


def propose_avsattning(input_: dict[str, Any]) -> dict[str, Any] | None:
  """The proposed periodiseringsfond avsättning (`{amount, computation, ...}`) or None. `input_` keys are the TS
  PfondAvsattningInput's in snake_case (skattemassigt_resultat_before_avsattning, desired_amount, ...)."""
  raise PortStub("src/lib/bokslut/reserves/periodiseringsfond-service.ts:proposeAvsattning")


async def calculate_bolagsskatt(session: Any, company_id: str, fiscal_period_id: str, input_: dict[str, Any] | None = None) -> dict[str, Any] | None:
  """The proposed bolagsskatt disposition (`{amount, computation, lines}`) or None. `input_` keys are the TS
  BolagsskattInput's in snake_case (result_before_tax_override, manual_adjustments, ...)."""
  raise PortStub("src/lib/bokslut/tax-provision/bolagsskatt-calculator.ts:calculateBolagsskatt")
