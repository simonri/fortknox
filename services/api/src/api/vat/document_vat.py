"""The VAT of a received document (a supplier invoice, or a self-billing invoice a customer issued in our name), per rate,
the way the document states it (port of src/lib/vat/document-vat.ts, in part: allocateDocumentVat, ported early by
invoicing.delta.05 for the self-billed sale; statedVatFromExtraction comes with vat.api.02).

Rounding VAT per line and summing the rounded lines drifts from the document, which computes the VAT on the
beskattningsunderlag per rate (ML 17 kap. 24 § p.9 and 11; EN 16931 BR-CO-17): the register then carries a receivable or a
payable one öre off the document, and every payment leaves a residual somebody has to clear by hand (crm#1367). So the VAT
of each rate is either the document's own figure (`stated`, accepted within the per-line rounding a seller may have used) or
the VAT on the summed base, and that figure is spread back onto the lines, moving a line at most one öre from its own
rounding. Invoices we issue ourselves keep the per-line rule (compute_line_vat).

Every VAT figure comes from net_vat, and the spread ranks lines in integers (öre times basis points). The arithmetic runs on
the TS's doubles.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from api.bookkeeping.gross_split import net_vat
from api.money import js_math_round, to_double

_BP = 10_000  # basis points per 1.0


@dataclass(frozen=True, slots=True)
class DocumentVat:
  """DocumentVatResult: `line_vat` per line and `by_rate` ({rate, base, vat, source}, highest rate first); or, not ok, a
  VAT_BREAKDOWN_MISMATCH with its `details` ({rate, stated, computed, tolerance, reason})."""

  ok: bool
  line_vat: list[float] = field(default_factory=list)
  by_rate: list[dict[str, Any]] = field(default_factory=list)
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


def _to_ore(amount: Any) -> int:
  return int(js_math_round(to_double(amount) * 100))


def _rate_bp(rate: float) -> int:
  return int(js_math_round(rate * _BP))


def _tolerance_ore(lines: int) -> int:
  return min(max(1, lines // 2), 200)


def stated_vat_tolerance(lines: int) -> float:
  """statedVatTolerance: how far a document's stated VAT for one rate may sit from the VAT on its summed base: half an öre
  per line, never less than an öre and never more than 2 kr."""
  return _tolerance_ore(lines) / 100


def _mismatch(rate: float, reason: str, *, stated: Any = None, computed: float | None = None, tolerance: float | None = None) -> DocumentVat:
  return DocumentVat(ok=False, details={"rate": rate, "stated": stated, "computed": computed, "tolerance": tolerance, "reason": reason})


def _spread(lines: Sequence[_FreeLine], vat: list[float], delta: int) -> bool:
  """Move `delta` öre over the lines, one öre per line, largest remainder first; ties go to the larger line, then the
  earlier one. A line never moves to 0 or across its own sign. False when the lines cannot take the whole delta."""
  if delta == 0:
    return True
  step = 1 if delta > 0 else -1

  def takes(line: _FreeLine) -> bool:
    moved = line.own + step
    return moved != 0 and (moved > 0 if line.line_ore > 0 else moved < 0)

  eligible = sorted((line for line in lines if takes(line)), key=lambda line: (-step * (line.q - _BP * line.own), -abs(line.line_ore), line.index))
  count = abs(delta)
  if len(eligible) < count:
    return False
  for line in eligible[:count]:
    vat[line.index] = (line.own + step) / 100
  return True


def allocate_document_vat(lines: Sequence[Mapping[str, Any]], stated: Sequence[Mapping[str, Any]] | None = None) -> DocumentVat:
  """allocateDocumentVat: the VAT of every line ({lineTotal, rate as a fraction, overrideVat?}), so that each rate sums to
  the document's VAT for it.

  - A line with `overrideVat` keeps it; a rate whose lines all carry one is reported as `overrides`.
  - Without `stated`, each rate's VAT is the VAT on its summed base.
  - With `stated` ({rate, vatAmount}), it must name every rate above 0 that lines without an override carry, and only
    those, each within the tolerance of the VAT on the summed base. Anything else is a mismatch, never a silent correction.
  - A 0 % line carries 0, and a stated 0 % rate must state 0."""
  vat = [0.0] * len(lines)
  groups: dict[int, _Group] = {}
  for index, line in enumerate(lines):
    rate = to_double(line["rate"])
    bp = _rate_bp(rate)
    line_ore = _to_ore(line["lineTotal"])
    group = groups.setdefault(bp, _Group(rate=rate))
    group.base_ore += line_ore
    override = line.get("overrideVat")
    if override is not None:
      vat[index] = _to_ore(override) / 100
      group.override_ore += _to_ore(override)
      group.overrides += 1
      continue
    if bp == 0:
      continue
    own = _to_ore(net_vat(line_ore / 100, group.rate))
    vat[index] = own / 100
    group.free.append(_FreeLine(index=index, line_ore=line_ore, q=line_ore * bp, own=own))

  stated_by_bp: dict[int, Mapping[str, Any]] = {}
  for entry in stated or []:
    rate = to_double(entry["rate"])
    amount = to_double(entry["vatAmount"])
    bp = _rate_bp(rate)
    if bp in stated_by_bp:
      return _mismatch(rate, "duplicate_rate", stated=amount)
    stated_by_bp[bp] = entry
    if bp == 0:
      if _to_ore(amount) != 0:
        return _mismatch(rate, "outside_tolerance", stated=amount, computed=0, tolerance=0)
      continue
    stated_group = groups.get(bp)
    if stated_group is None:
      return _mismatch(rate, "rate_not_on_lines", stated=amount)
    if not stated_group.free or stated_group.overrides > 0:
      return _mismatch(rate, "rate_has_overrides", stated=amount)

  by_rate: list[dict[str, Any]] = []
  for bp, group in sorted(groups.items(), key=lambda entry: -entry[0]):
    if not group.free:
      # A 0 % rate, or a rate whose every line carries the caller's VAT.
      by_rate.append({"rate": group.rate, "base": group.base_ore / 100, "vat": group.override_ore / 100, "source": "computed" if bp == 0 else "overrides"})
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
      tolerance_ore = _tolerance_ore(len(group.free))
      if abs(stated_ore - computed_ore) > tolerance_ore:
        return _mismatch(
          group.rate, "outside_tolerance", stated=to_double(stated_entry["vatAmount"]), computed=computed_ore / 100, tolerance=tolerance_ore / 100
        )
      target_ore = stated_ore
      source = "stated"

    if not _spread(group.free, vat, target_ore - own_sum):
      if source == "stated":
        return _mismatch(group.rate, "cannot_spread", stated=target_ore / 100, computed=computed_ore / 100)
      # The lines cannot take the summed-base VAT one öre each without one reaching 0 or flipping sign (lines of a few
      # öre): keep each line's own rounding rather than book VAT a line cannot carry.
      for line in group.free:
        vat[line.index] = line.own / 100
      target_ore = own_sum
    by_rate.append({"rate": group.rate, "base": group.base_ore / 100, "vat": (target_ore + group.override_ore) / 100, "source": source})

  return DocumentVat(ok=True, line_vat=vat, by_rate=by_rate)
