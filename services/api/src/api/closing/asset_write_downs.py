"""The accumulated write-downs of an asset (src/lib/bokslut/assets/value-adjustments.ts). The movement's shape only,
which the note on anläggningstillgångar sums; closing.api.11 ports the functions that compute it."""

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class WriteDownMovement:
  """A year's movement in accumulated write-downs (ÅRL 4 kap. 5 §)."""

  opening: Decimal
  written_down: Decimal
  reversed: Decimal
  disposed: Decimal
  closing: Decimal
