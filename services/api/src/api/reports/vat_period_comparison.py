"""The VAT close check's period comparison (port of src/lib/reports/vat-period-comparison.ts; `sanity` on gnubok_vat_close_check and
`details.sanity` on the v1 compliance check): how this momsperiod's sales compare with the previous period of the same length.
Advisory: it never changes ready_to_close.

Per rate, from output VAT (#129): rutor 10, 11 and 12 each carry one rate's output VAT, so ruta / rate is that rate's taxable base.
Ruta 05 holds the sales of every rate in one box, so the older ratio ruta 10 / ruta 05 moves with the sales mix.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from api.common.format import format_kronor, intl_decimal
from api.money import from_double, round_ore, round_ore_double, round_to_whole_kronor, sum_ore, to_double

VAT_SANITY_FLOOR_KRONOR = 25_000
"""Sales this small are not compared: a rate share only when both periods' taxable base reaches it, a rate's base must move at least
this much, and revenue_drop / revenue_spike stay quiet unless the larger period's ruta 05 reaches it."""
RATE_SHARE_SHIFT_MIN_POINTS = 15
RATE_BASE_CHANGE_MIN_PCT_OF_TOTAL = 10
"""The rate's base must also move by this percent of the larger period's total base (or by the floor, whichever is more), so a share
that moves only because another rate grew does not fire."""
REVENUE_DROP_PCT = 50
REVENUE_SPIKE_PCT = 200

_RATES = (("25", "ruta10", 0.25), ("12", "ruta11", 0.12), ("6", "ruta12", 0.06))


@dataclass(frozen=True, slots=True)
class _PeriodSales:
  """One period as the comparison reads it, in the TS's doubles. `shares` is None when there is nothing to share: no positive total,
  or a rate whose credit notes exceed its sales."""

  sales: float
  bases: dict[str, float]
  total: float
  shares: dict[str, float] | None


def _period_sales(rutor: Mapping[str, Any]) -> _PeriodSales:
  bases = {rate: round_ore_double(to_double(rutor[ruta]) / factor) for rate, ruta, factor in _RATES}
  total = to_double(sum_ore(bases.values()))
  shareable = total > 0 and all(base >= 0 for base in bases.values())
  shares = {rate: round_ore_double(base / total * 100) for rate, base in bases.items()} if shareable else None
  return _PeriodSales(to_double(rutor["ruta05"]), bases, total, shares)


def _percent(value: float) -> str:
  return f"{intl_decimal(value, maximum_fraction_digits=1)} %"


def _whole_kronor(value: float) -> str:
  return format_kronor(round_to_whole_kronor(value))


def _rate_share_shifts(current: _PeriodSales, previous: _PeriodSales) -> list[dict[str, Any]]:
  if not current.shares or not previous.shares or min(current.total, previous.total) < VAT_SANITY_FLOOR_KRONOR:
    return []
  min_base_change = max(VAT_SANITY_FLOOR_KRONOR, max(current.total, previous.total) * RATE_BASE_CHANGE_MIN_PCT_OF_TOTAL / 100)
  anomalies = []
  for rate, _, _ in _RATES:
    points = round_ore_double(current.shares[rate] - previous.shares[rate])
    base_change = round_ore_double(current.bases[rate] - previous.bases[rate])
    if abs(points) < RATE_SHARE_SHIFT_MIN_POINTS or abs(base_change) < min_base_change:
      continue
    anomalies.append(
      {
        "kind": "rate_share_shift",
        "rate": rate,
        "current": from_double(current.shares[rate]),
        "previous": from_double(previous.shares[rate]),
        "delta_pct": from_double(points),
        "current_base": from_double(current.bases[rate]),
        "previous_base": from_double(previous.bases[rate]),
        "message": f"Andelen av försäljningen med {rate} % moms {'steg' if points > 0 else 'föll'} från "
        + f"{_percent(previous.shares[rate])} till {_percent(current.shares[rate])} jämfört med "
        + f"föregående period (beskattningsunderlaget {'ökade' if base_change > 0 else 'minskade'} med "
        + f"{_whole_kronor(abs(base_change))}): kontrollera att försäljningen har rätt momssats. "
        + "Har försäljningen faktiskt ändrats är det inget fel.",
      }
    )
  return anomalies


def _revenue_change(current: float, previous: float) -> list[dict[str, Any]]:
  if previous <= 0 or max(current, previous) < VAT_SANITY_FLOOR_KRONOR:
    return []
  delta = round_ore_double((current - previous) / previous * 100)
  drop = delta < -REVENUE_DROP_PCT
  if not drop and delta <= REVENUE_SPIKE_PCT:
    return []
  return [
    {
      "kind": "revenue_drop" if drop else "revenue_spike",
      "current": from_double(current),
      "previous": from_double(previous),
      "delta_pct": from_double(delta),
      "message": f"Försäljningen i ruta 05 {'föll' if drop else 'steg'} {_percent(abs(delta))} jämfört med "
      + f"föregående period (från {_whole_kronor(previous)} till {_whole_kronor(current)}): "
      + ("bekräfta att alla fakturor är bokförda" if drop else "kontrollera att inget bokats två gånger"),
    }
  ]


def _shares(period: _PeriodSales | None) -> dict[str, Decimal] | None:
  return {rate: from_double(share) for rate, share in period.shares.items()} if period and period.shares else None


def compare_vat_periods(current: Mapping[str, Any], previous: Mapping[str, Any] | None) -> dict[str, Any]:
  """compareVatPeriods: `{anomalies, ratios}` of a momsperiod against the one before it. `previous` is None when that period could not
  be read: nothing is compared and previous_period_compared says so. The three output_vat_ratio figures are deprecated and kept as
  they were, since details.sanity is public on v1."""
  now = _period_sales(current)
  before = _period_sales(previous) if previous is not None else None
  return {
    "anomalies": [*_rate_share_shifts(now, before), *_revenue_change(now.sales, before.sales)] if before else [],
    "ratios": {
      "rate_shares": {"current": _shares(now), "previous": _shares(before)},
      "output_vat_ratio_25": round_ore(to_double(current["ruta10"]) / now.sales * 100) if now.sales > 0 else Decimal(0),
      "output_vat_ratio_12": Decimal(0),
      "output_vat_ratio_6": Decimal(0),
      "previous_period_compared": previous is not None,
    },
  }
