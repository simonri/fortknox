"""The depreciation figures of the note on anläggningstillgångar
(src/lib/bokslut/arsredovisning/asset-note-figures.ts)."""

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class AssetDepreciationFigures:
  # Accumulated depreciation on the books at period start.
  ib_ack: Decimal
  # Depreciation charged during the period (posted schedule, else engine).
  arets_avskrivning: Decimal
  # Accumulated depreciation reversed on in-period disposal.
  avgaende_ack: Decimal
