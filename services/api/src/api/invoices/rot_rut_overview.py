"""The "Redo att begäras" tile on /invoices/rot-rut (port of src/lib/invoices/rot-rut-overview.ts).

An invoice is ready when it is paid and complete for its kind's begäran file, and it leaves the list the moment that file
is generated (the begäran row holds it). ROT and RUT go in a HUS file, grön teknik in its own Begaran file; all three are
counted the same way.
"""

from collections.abc import Mapping
from typing import TypedDict

from api.invoices.service import DeductionType


class ReadyTilePart(TypedDict):
  kind: DeductionType
  count: int


class ReadyTile(TypedDict):
  # Invoices ready for a begäran file, every kind.
  ready: int
  # The kinds with at least one ready invoice, in order.
  parts: list[ReadyTilePart]


def ready_tile_of(counts: Mapping[DeductionType, int]) -> ReadyTile:
  kinds: tuple[DeductionType, ...] = ("rot", "rut", "gron_teknik")
  parts: list[ReadyTilePart] = [{"kind": kind, "count": counts[kind]} for kind in kinds if counts[kind] > 0]
  return {"ready": sum(part["count"] for part in parts), "parts": parts}
