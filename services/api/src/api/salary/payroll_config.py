"""The year's statutory payroll figures from salary_payroll_config (port of src/lib/salary/payroll-config.ts, ported
early by salary.api.01). Values keep PostgREST's JSON shape (numeric as a JSON number) because the config is answered
as is by GET /salary/payroll-config/{year} and snapshotted into salary_runs.calculation_params.
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt
from api.bookkeeping.rows import pg_row

# camelCase key -> salary_payroll_config column, in PayrollConfig's declaration order.
_FIELDS = (
  ("configYear", "config_year"),
  ("avgifterTotal", "avgifter_total"),
  ("avgifterAlderspension", "avgifter_alderspension"),
  ("avgifterSjukforsakring", "avgifter_sjukforsakring"),
  ("avgifterForaldraforsakring", "avgifter_foraldraforsakring"),
  ("avgifterEfterlevandepension", "avgifter_efterlevandepension"),
  ("avgifterArbetsmarknad", "avgifter_arbetsmarknad"),
  ("avgifterArbetsskada", "avgifter_arbetsskada"),
  ("avgifterAllmanLoneavgift", "avgifter_allman_loneavgift"),
  ("avgifterReduced65plus", "avgifter_reduced_65plus"),
  ("avgifterYouthRate", "avgifter_youth_rate"),
  ("avgifterYouthSalaryCap", "avgifter_youth_salary_cap"),
  ("avgifterVaxaStodRate", "avgifter_vaxa_stod_rate"),
  ("avgifterVaxaStodCap", "avgifter_vaxa_stod_cap"),
  ("avgifterMinimumAnnual", "avgifter_minimum_annual"),
  ("egenavgifterTotal", "egenavgifter_total"),
  ("slpRate", "slp_rate"),
  ("prisbasbelopp", "prisbasbelopp"),
  ("inkomstbasbelopp", "inkomstbasbelopp"),
  ("maxPgi", "max_pgi"),
  ("sgiCeiling", "sgi_ceiling"),
  ("statligSkattBrytpunkt", "statlig_skatt_brytpunkt"),
  ("traktamenteHeldag", "traktamente_heldag"),
  ("traktamenteHalvdag", "traktamente_halvdag"),
  ("traktamenteNatt", "traktamente_natt"),
  ("milersattningEgenBil", "milersattning_egen_bil"),
  ("milersattningFormansbilFossil", "milersattning_formansbil_fossil"),
  ("milersattningFormansbilEl", "milersattning_formansbil_el"),
  ("kostformanHeldag", "kostforman_heldag"),
  ("kostformanLunch", "kostforman_lunch"),
  ("kostformanFrukost", "kostforman_frukost"),
  ("friskvardCap", "friskvard_cap"),
  ("bilformanSlr", "bilforman_slr"),
  ("sjuklonRate", "sjuklon_rate"),
  ("karensavdragFactor", "karensavdrag_factor"),
  ("maxKarensavdragPerYear", "max_karensavdrag_per_year"),
  ("reducedAvgiftAge", "reduced_avgift_age"),
)


class PayrollConfigMissingError(Exception):
  """The year has no salary_payroll_config row yet: nothing the caller can fix, nothing to retry."""

  code = "SALARY_PAYROLL_CONFIG_MISSING"

  def __init__(self, year: int) -> None:
    super().__init__(
      f"Payroll rates for {year} are not loaded yet; payroll, trips and allowances dated {year} cannot be calculated until they are."
    )
    self.year = year
    self.name = "PayrollConfigMissingError"


async def load_payroll_config(session: AsyncSession, year: int) -> dict[str, Any]:
  """The year's PayrollConfig. Raises PayrollConfigMissingError when the year has no row, and the database error
  itself when the read fails, so a connection problem is never reported as missing rates."""
  result = await attempt(session, "SELECT * FROM salary_payroll_config WHERE config_year = :y", {"y": year})
  if result.error is not None:
    raise result.error
  if len(result.rows) > 1:
    # maybeSingle() on several rows is PostgREST's PGRST116 error.
    raise RuntimeError("JSON object requested, multiple (or no) rows returned")
  if not result.rows:
    raise PayrollConfigMissingError(year)
  data = pg_row(result.rows[0])
  return {key: data.get(column) for key, column in _FIELDS}


def serialize_payroll_config(config: dict[str, Any]) -> dict[str, Any]:
  """Payroll config for snapshot storage in salary_runs.calculation_params."""
  return {**config}
