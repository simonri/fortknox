"""The momsdeklaration as it is filed, in whole kronor (port of src/lib/reports/vat-manual-filing.ts). Labels are Skatteverket's own
form labels and stay Swedish."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from api.common.shared_types import VAT_RUTA_LABELS

# (10+11+12+30+31+32+60+61+62) - 48 = 49, SKV 4700.
_OUTPUT_VAT_RUTOR = ("ruta10", "ruta11", "ruta12", "ruta30", "ruta31", "ruta32", "ruta60", "ruta61", "ruta62")


def build_filed_amounts(rutor: Mapping[str, Any]) -> dict[str, Any]:
  """buildFiledAmounts: {amounts, net}, Decimals: every ruta truncated toward zero to whole kronor (öretal faller bort, SFF 2011:1261 22 kap.
  1 §: dropped, not rounded) and the ruta 49 net recomputed from the truncated rutor, signed (positive = att betala, negative = att
  återfå).

  The one definition of a momsdeklaration's whole-krona amounts: the PDF, the eSKD file, the settlement proposal and the Skatteverket
  payload all take them from here, since a second rule in any of them files one amount and books another."""
  amounts = {ruta: Decimal(int(rutor.get(ruta) or 0)) for ruta in VAT_RUTA_LABELS}
  net = sum(amounts[ruta] for ruta in _OUTPUT_VAT_RUTOR) - amounts["ruta48"]
  return {"amounts": {**amounts, "ruta49": net}, "net": net}


def build_manual_filing_rows(rutor: Mapping[str, Any]) -> list[dict[str, Any]]:
  """buildManualFilingRows: {ruta, label, amount, isNet?} for the boxes a manual filer types in: the populated ones, ruta 48 always,
  in form order, and the ruta 49 net last, its direction in the label and its amount absolute."""
  filed = build_filed_amounts(rutor)
  rows: list[dict[str, Any]] = [
    {"ruta": ruta.removeprefix("ruta"), "label": VAT_RUTA_LABELS[ruta], "amount": amount}
    for ruta, amount in sorted(filed["amounts"].items())
    if ruta != "ruta49" and (amount != 0 or ruta == "ruta48")
  ]
  net = filed["net"]
  return [*rows, {"ruta": "49", "label": "Moms att betala" if net >= 0 else "Moms att återfå", "amount": abs(net), "isNet": True}]
