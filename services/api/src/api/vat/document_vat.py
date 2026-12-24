"""The VAT of a received document (a supplier invoice, or a self-billing invoice a customer issued in our name), per rate,
the way the document states it: port of src/lib/vat/document-vat.ts, pinned to the TS by
tests/parity/vat/test_parity_document_vat.py.

Rounding VAT per line and summing the rounded lines drifts from the document, which computes the VAT on the
beskattningsunderlag per rate (ML 17 kap. 24 § p.9 and 11; EN 16931 BR-CO-17; crm#1367). So the VAT of each rate is either
the document's own figure (`stated`, accepted within the per-line rounding a seller may have used) or the VAT on the
summed base, spread back onto the lines, moving a line at most one öre from its own rounding.

Computed on doubles in whole öre and basis points, as the TS, so the rounding decides on the exact amount.
"""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from functools import cmp_to_key
from typing import Any, Literal

from api.bookkeeping.gross_split import net_vat
from api.common.js_json import js_to_number
from api.money import Number, js_math_round, to_double

type DocumentVatMismatchReason = Literal["outside_tolerance", "rate_not_on_lines", "rate_missing", "rate_has_overrides", "duplicate_rate", "cannot_spread"]

_BP = 10000


@dataclass(slots=True)
class DocumentVatResult:
  """`{ ok: true, lineVat, byRate }`, or `{ ok: false, code: 'VAT_BREAKDOWN_MISMATCH', details }`."""

  ok: bool
  line_vat: list[float] = field(default_factory=list)
  by_rate: list[dict[str, Any]] = field(default_factory=list)
  code: str | None = None
  details: dict[str, Any] | None = None


@dataclass(slots=True)
class _FreeLine:
  index: int
  line_ore: int
  q: int  # exact VAT in öre times BP
  own: int  # the line's own rounding, in öre


@dataclass(slots=True)
class _Group:
  rate: float
  free: list[_FreeLine] = field(default_factory=list)
  override_ore: int = 0
  overrides: int = 0
  base_ore: int = 0


def _to_ore(amount: Number) -> int:
  return int(js_math_round(to_double(amount) * 100))


def _rate_bp(rate: Number) -> int:
  return int(js_math_round(to_double(rate) * _BP))


def _stated_vat_tolerance_ore(lines: int) -> int:
  return min(max(1, lines // 2), 200)


def stated_vat_tolerance(lines: int) -> float:
  """How far a document's stated VAT for one rate may sit from the VAT on its summed base and still be the same VAT: half
  an öre per line, never less than an öre and never more than 2 kr."""
  return _stated_vat_tolerance_ore(lines) / 100


def _mismatch(
  rate: Number, reason: DocumentVatMismatchReason, *, stated: Number | None = None, computed: float | None = None, tolerance: float | None = None
) -> DocumentVatResult:
  return DocumentVatResult(
    ok=False,
    code="VAT_BREAKDOWN_MISMATCH",
    details={"rate": rate, "stated": stated, "computed": computed, "tolerance": tolerance, "reason": reason},
  )


def _spread(lines: list[_FreeLine], vat: list[float], delta: int) -> bool:
  """Move `delta` öre over the lines, one öre per line, largest remainder first; ties go to the larger line, then the
  earlier one. A line never moves to 0 or across its own sign. False when the lines cannot take the whole delta."""
  if delta == 0:
    return True
  step = 1 if delta > 0 else -1

  def can_move(line: _FreeLine) -> bool:
    moved = line.own + step
    return moved != 0 and (moved > 0 if line.line_ore > 0 else moved < 0)

  def compare(a: _FreeLine, b: _FreeLine) -> int:
    ra, rb = a.q - _BP * a.own, b.q - _BP * b.own
    if ra != rb:
      return rb - ra if step > 0 else ra - rb
    return (abs(b.line_ore) - abs(a.line_ore)) or a.index - b.index

  eligible = sorted((line for line in lines if can_move(line)), key=cmp_to_key(compare))
  count = abs(delta)
  if len(eligible) < count:
    return False
  for line in eligible[:count]:
    vat[line.index] = (line.own + step) / 100
  return True


def allocate_document_vat(lines: Sequence[Mapping[str, Any]], stated: Sequence[Mapping[str, Any]] | None = None) -> DocumentVatResult:
  """The VAT of every line (`{lineTotal, rate, overrideVat?}`), so that each rate sums to the document's VAT for it.

  - A line with `overrideVat` keeps it, and a rate whose lines all carry one is reported as `overrides`.
  - Without `stated` (`{rate, vatAmount}`), each rate's VAT is the VAT on its summed base.
  - With `stated`, it must name every rate above 0 that lines without an override carry, and only those; each figure must
    sit within stated_vat_tolerance of the VAT on the summed base. Anything else is a VAT_BREAKDOWN_MISMATCH, never a
    silent correction.
  - A 0 % line carries 0, and a stated 0 % rate must state 0."""
  vat = [0.0] * len(lines)
  groups: dict[int, _Group] = {}
  for index, line in enumerate(lines):
    bp = _rate_bp(line["rate"])
    line_ore = _to_ore(line["lineTotal"])
    group = groups.setdefault(bp, _Group(rate=to_double(line["rate"])))
    group.base_ore += line_ore
    if line.get("overrideVat") is not None:
      override_ore = _to_ore(line["overrideVat"])
      vat[index] = override_ore / 100
      group.override_ore += override_ore
      group.overrides += 1
      continue
    if bp == 0:
      continue
    own = _to_ore(net_vat(line_ore / 100, group.rate))
    vat[index] = own / 100
    group.free.append(_FreeLine(index=index, line_ore=line_ore, q=line_ore * bp, own=own))

  stated_by_bp: dict[int, Mapping[str, Any]] = {}
  for entry in stated or []:
    bp = _rate_bp(entry["rate"])
    if bp in stated_by_bp:
      return _mismatch(entry["rate"], "duplicate_rate", stated=entry["vatAmount"])
    stated_by_bp[bp] = entry
    if bp == 0:
      if _to_ore(entry["vatAmount"]) != 0:
        return _mismatch(entry["rate"], "outside_tolerance", stated=entry["vatAmount"], computed=0, tolerance=0)
      continue
    stated_group = groups.get(bp)
    if stated_group is None:
      return _mismatch(entry["rate"], "rate_not_on_lines", stated=entry["vatAmount"])
    if not stated_group.free or stated_group.overrides > 0:
      return _mismatch(entry["rate"], "rate_has_overrides", stated=entry["vatAmount"])

  by_rate: list[dict[str, Any]] = []
  for bp, group in sorted(groups.items(), key=lambda pair: -pair[0]):
    base = group.base_ore / 100
    if not group.free:
      # A 0 % rate, or a rate whose every line carries the caller's VAT.
      by_rate.append({"rate": group.rate, "base": base, "vat": group.override_ore / 100, "source": "computed" if bp == 0 else "overrides"})
      continue
    computed_ore = _to_ore(net_vat(sum(line.line_ore for line in group.free) / 100, group.rate))
    own_sum = sum(line.own for line in group.free)

    target_ore = computed_ore
    source = "computed"
    if stated_by_bp:
      stated_entry = stated_by_bp.get(bp)
      if stated_entry is None:
        return _mismatch(group.rate, "rate_missing", computed=computed_ore / 100)
      stated_ore = _to_ore(stated_entry["vatAmount"])
      tolerance_ore = _stated_vat_tolerance_ore(len(group.free))
      if abs(stated_ore - computed_ore) > tolerance_ore:
        return _mismatch(group.rate, "outside_tolerance", stated=stated_entry["vatAmount"], computed=computed_ore / 100, tolerance=tolerance_ore / 100)
      target_ore = stated_ore
      source = "stated"

    if not _spread(group.free, vat, target_ore - own_sum):
      if source == "stated":
        return _mismatch(group.rate, "cannot_spread", stated=target_ore / 100, computed=computed_ore / 100)
      # The lines cannot take the summed-base VAT one öre each without one reaching 0 or flipping sign: keep each line's
      # own rounding rather than book VAT a line cannot carry.
      for line in group.free:
        vat[line.index] = line.own / 100
      target_ore = own_sum

    by_rate.append({"rate": group.rate, "base": base, "vat": (target_ore + group.override_ore) / 100, "source": source})

  return DocumentVatResult(ok=True, line_vat=vat, by_rate=by_rate)


def _js_number_of(value: Any) -> float:
  """`Number(value)` of an extracted field that is there: null is 0, a string is parsed, anything else is NaN."""
  if value is None:
    return 0.0
  if isinstance(value, str):
    return js_to_number(value)
  if isinstance(value, bool):
    return float(value)
  return to_double(value) if isinstance(value, int | float | Decimal) else math.nan


def stated_vat_from_extraction(extracted: Mapping[str, Any] | None, line_rates: Sequence[Number]) -> list[dict[str, float]] | None:
  """statedVatFromExtraction: the per-rate VAT ({rate, vatAmount}) an extracted document states, for the rates its lines
  carry: the document's `vatBreakdown` (percent rates), else its single VAT total when every line above 0 % carries the
  same rate. None when the document states nothing usable; the caller then computes on the sum."""
  if not extracted:
    return None
  positive_rates = list(dict.fromkeys(_rate_bp(rate) for rate in line_rates if to_double(rate) > 0))
  if not positive_rates:
    return None

  breakdown = []
  for entry in extracted.get("vatBreakdown") or []:
    rate = _js_number_of(entry["rate"]) if "rate" in entry else math.nan
    amount = _js_number_of(entry["amount"]) if "amount" in entry else math.nan
    if not math.isfinite(rate) or not math.isfinite(amount) or rate <= 0:
      continue
    breakdown.append({"rate": rate / 100 if rate > 1 else rate, "vatAmount": amount})
  if breakdown:
    stated = [next((entry for entry in breakdown if _rate_bp(entry["rate"]) == bp), None) for bp in positive_rates]
    return None if None in stated else [dict(entry) for entry in stated if entry is not None]

  total = (extracted.get("totals") or {}).get("vatAmount")
  if len(positive_rates) == 1 and total is not None and math.isfinite(_js_number_of(total)):
    return [{"rate": positive_rates[0] / _BP, "vatAmount": _js_number_of(total)}]
  return None
