"""Regionalt stöd: the särskilt avdrag from arbetsgivaravgifterna for work at a fast driftställe in a stödområde (PH 208)
(port of src/lib/salary/regional-support.ts, ported early by salary.delta.05: the AGI declares it).

Lagen (2001:1170) om särskilda avdrag i vissa fall vid avgiftsberäkningen, 2 § as amended from 2026-01-01 (prop.
2025/26:24): 10 % of the avgiftsunderlag for avgiftspliktig ersättning, at most 7 100 kr per month. Ersättning on which
only ålderspensionsavgift is paid is no avgiftspliktig ersättning under the lag. The company attests that it qualifies
with company_settings.salary_regional_support; the setting is frozen into the run's calculation_params at :calculate,
so the booking and the AGI of one run always read the same answer.

AGI: HU fields UlagRegionaltStod FK471 and AvdragRegionaltStod FK476, both or neither (S_106, S_108), FK476 at most
10 % of FK471 and at most 7 100 kr (S_109, P_032). FK487, the booked 2731 and the payment are the avgift AFTER the
avdrag (B_006).

Not covered, as upstream: FK463 Annat driftstöd, a lower cap for a company sharing the 7 100 kr inside a koncern, and
per-employee eligibility.
"""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from api.money import to_double, truncate_to_whole_kronor
from api.salary.declared_avgifter import declared_avgifter_rows_for_run, reporting_category

# Avdrag in percent of the underlag (Skatteverket procentnyckel P_032).
REGIONAL_SUPPORT_PERCENT = 10
# Highest avdrag per redovisningsperiod, whole kronor (kontroll S_109).
REGIONAL_SUPPORT_MAX_PER_PERIOD = 7100
# The key the run's calculation_params snapshot carries the setting under.
REGIONAL_SUPPORT_PARAM = "salary_regional_support"


@dataclass(frozen=True, slots=True)
class RegionalSupport:
  """FK471 underlag and FK476 deduction, whole kronor."""

  underlag: float
  deduction: float


def regional_support_enabled(calculation_params: Mapping[str, Any] | None) -> bool:
  """True when the run was calculated with regionalt stöd on (its frozen snapshot)."""
  return (calculation_params or {}).get(REGIONAL_SUPPORT_PARAM) is True


def compute_regional_support(rows: Sequence[Mapping[str, Any]]) -> RegionalSupport | None:
  """FK471 and FK476 for one run's rows ({basis, rate, category, overrideAmount}), or None when nothing qualifies.

  A row forms underlag when the engine computed it at a sats above the ålderspensionsavgift: full rate or youth (B_002).
  Left out: 65+-reduced rows, rows with no avgift, and rows with a manual avgifter_amount_override, whose number is
  filed as is and may already carry a reduction."""
  underlag = 0.0
  for row in rows:
    rate = to_double(row["rate"])
    if row.get("overrideAmount") is not None or not rate > 0 or reporting_category(rate, row.get("category")) == "reduced65plus":
      continue
    row_underlag = to_double(truncate_to_whole_kronor(row["basis"]))
    if row_underlag > 0:
      underlag += row_underlag
  deduction = min(float(math.trunc(underlag * REGIONAL_SUPPORT_PERCENT / 100)), float(REGIONAL_SUPPORT_MAX_PER_PERIOD))
  return RegionalSupport(underlag=underlag, deduction=deduction) if deduction > 0 else None


def regional_support_for_run(rows: Sequence[Mapping[str, Any]], calculation_params: Mapping[str, Any] | None) -> RegionalSupport | None:
  """The regionalt stöd a run's AGI declares: None unless the run was calculated with the setting on. Reads the rows
  exactly as the declared avgifter do."""
  if not regional_support_enabled(calculation_params):
    return None
  return compute_regional_support(declared_avgifter_rows_for_run(rows))
