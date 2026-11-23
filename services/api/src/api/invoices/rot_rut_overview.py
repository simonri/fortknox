"""The "Redo att begäras" tile on /invoices/rot-rut (port of src/lib/invoices/rot-rut-overview.ts).

ROT and RUT invoices are ready: paid and complete, and each one leaves the list the moment its begäran file is
generated (the begäran row holds it). Grön teknik is never counted as ready. Its payout is requested in Skatteverkets
e-tjänst for grön teknik, which writes nothing back here, so an invoice requested and paid through the e-tjänst would
read "ready" forever and invite a second, incorrect claim. The tile shows grön teknik apart instead: paid invoices whose
request window (31 January after the payment year) is still open, without claiming that they are unrequested. When the
Begaran GRON_TEKNIK file records begäran rows, grön teknik can join the ready count like ROT and RUT.
"""

from collections.abc import Mapping
from typing import TypedDict

from api.invoices.service import HusDeductionType


class ReadyTilePart(TypedDict):
  kind: HusDeductionType
  count: int


class ReadyTile(TypedDict):
  # ROT + RUT invoices ready for a begäran file.
  ready: int
  # The ROT/RUT kinds with at least one ready invoice, in order.
  parts: list[ReadyTilePart]
  # Paid grön teknik invoices still inside their request window.
  gronTeknikOpen: int


def ready_tile_of(counts: Mapping[str, int]) -> ReadyTile:
  """counts: {rot, rut, gronTeknikOpen}."""
  kinds: tuple[HusDeductionType, ...] = ("rot", "rut")
  parts: list[ReadyTilePart] = [{"kind": kind, "count": counts[kind]} for kind in kinds if counts[kind] > 0]
  return {"ready": counts["rot"] + counts["rut"], "parts": parts, "gronTeknikOpen": counts["gronTeknikOpen"]}
