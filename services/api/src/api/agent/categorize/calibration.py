"""Calibration for the auto-booking cascade, step 4 (port of src/lib/agent/categorize/calibration.ts).

The selector's combined confidence is not a probability until it is fitted against what was booked. This turns (confidence, was
correct) samples into a monotonic calibrator (isotonic regression) and decides the auto, suggest or review band from the
calibrated probability. Without a calibrator `band_for` never answers 'auto': an unproven score must not silently book. Pure
functions; the samples come from the caller. Scores are floats, as in the TS; `amount` is only compared with the cap."""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal


@dataclass(frozen=True, slots=True)
class Sample:
  # The raw combined confidence the selector reported, in [0, 1].
  confidence: float
  # The proposed account was the one booked, unedited.
  correct: bool


@dataclass(frozen=True, slots=True)
class CalibrationPoint:
  raw: float
  calibrated: float


@dataclass(frozen=True, slots=True)
class Calibrator:
  """A monotonic non-decreasing mapping from raw confidence to calibrated probability, points ascending."""

  points: Sequence[CalibrationPoint]
  fitted_on: int


@dataclass(frozen=True, slots=True)
class ReliabilityBucket:
  lo: float
  hi: float
  n: int
  mean_confidence: float
  accuracy: float


def _clamp01(x: float) -> float:
  return 0 if x < 0 else 1 if x > 1 else x


def reliability_by_bucket(samples: Sequence[Sample], bins: int = 10) -> list[ReliabilityBucket]:
  """reliabilityByBucket: the empirical accuracy per confidence bucket; the gap to the mean confidence is the miscalibration."""
  out: list[ReliabilityBucket] = []
  for b in range(bins):
    lo, hi = b / bins, (b + 1) / bins
    bucket = [s for s in samples if s.confidence >= lo and (s.confidence <= hi if b == bins - 1 else s.confidence < hi)]
    n = len(bucket)
    # Added one by one, as the TS reduces them: sum() compensates the rounding.
    total = 0.0
    for s in bucket:
      total += s.confidence
    out.append(ReliabilityBucket(lo=lo, hi=hi, n=n, mean_confidence=total / n if n else 0, accuracy=sum(1 for s in bucket if s.correct) / n if n else 0))
  return out


def expected_calibration_error(samples: Sequence[Sample], bins: int = 10) -> float:
  """expectedCalibrationError: the sample-weighted average |confidence - accuracy| across buckets; 0 is perfectly calibrated."""
  err = 0.0
  for bucket in reliability_by_bucket(samples, bins) if samples else []:
    if bucket.n:
      err += (bucket.n / len(samples)) * abs(bucket.mean_confidence - bucket.accuracy)
  return err


@dataclass(slots=True)
class _Block:
  # The highest raw confidence in the block: a step boundary.
  x: float
  sum: int
  count: int

  @property
  def mean(self) -> float:
    return self.sum / self.count


def fit_isotonic(samples: Sequence[Sample], min_samples: int = 200) -> Calibrator | None:
  """fitIsotonic: pool-adjacent-violators. None below `min_samples`: the caller then stays uncalibrated."""
  if len(samples) < min_samples:
    return None
  blocks: list[_Block] = []
  for s in sorted(samples, key=lambda s: s.confidence):
    blocks.append(_Block(x=s.confidence, sum=1 if s.correct else 0, count=1))
    while len(blocks) >= 2 and blocks[-1].mean < blocks[-2].mean:
      b, a = blocks.pop(), blocks.pop()
      blocks.append(_Block(x=max(a.x, b.x), sum=a.sum + b.sum, count=a.count + b.count))
  return Calibrator(points=[CalibrationPoint(raw=b.x, calibrated=_clamp01(b.mean)) for b in blocks], fitted_on=len(samples))


def calibrate(raw: float, calibrator: Calibrator) -> float:
  """calibrate: a step function, the calibrated value of the first point at or above `raw`, clamped to the ends."""
  r = _clamp01(raw)
  if not calibrator.points:
    return r
  return next((p.calibrated for p in calibrator.points if r <= p.raw), calibrator.points[-1].calibrated)


type Band = Literal["auto", "suggest", "review"]


def band_for(
  raw_confidence: float,
  calibrator: Calibrator | None,
  *,
  amount: Decimal | int | float | None = None,
  auto_book_amount_cap: Decimal | int | float = 2000,
  auto_threshold: float = 0.95,
  suggest_threshold: float = 0.7,
) -> Band:
  """bandFor: auto only with a real calibrator, a high calibrated probability and an amount (SEK) up to the cap."""
  p = calibrate(raw_confidence, calibrator) if calibrator else _clamp01(raw_confidence)
  if calibrator and p >= auto_threshold and (amount is None or abs(amount) <= auto_book_amount_cap):
    return "auto"
  return "suggest" if p >= suggest_threshold else "review"
