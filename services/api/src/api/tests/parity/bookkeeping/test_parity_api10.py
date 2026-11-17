"""bookkeeping.api.10 against Accounted, recorded by docs/port/tools/parity/record_bookkeeping_api10.py:
api.bookkeeping.kontantmetod_cutoff's build_cutoff_note, and cutoff_preview_fingerprint over seeded collections with
the lines build_cutoff_lines builds from them (the hash covers JSON.stringify of the collection, so key order and the
number text are what is compared).

The amounts are the TS's doubles: the recorded amounts go in as floats.
"""

from decimal import Decimal
from typing import Any

from api.bookkeeping.kontantmetod_cutoff import (
  CutoffCollection,
  CutoffPayable,
  CutoffReceivable,
  build_cutoff_lines,
  build_cutoff_note,
  cutoff_preview_fingerprint,
)


def _to_float(value: Any) -> Any:
  if isinstance(value, Decimal):
    return float(value)
  if isinstance(value, int) and not isinstance(value, bool):
    return float(value)
  if isinstance(value, dict):
    return {k: _to_float(v) for k, v in value.items()}
  if isinstance(value, list):
    return [_to_float(v) for v in value]
  return value


def _collection(raw: dict[str, Any]) -> CutoffCollection:
  return CutoffCollection(
    receivables=[
      CutoffReceivable(
        id=r["id"],
        reference=r["reference"],
        vat_treatment=r["vatTreatment"],
        outstanding=_to_float(r["outstanding"]),
        vat=_to_float(r["vat"]),
        goods_delivery_country=r["goodsDeliveryCountry"],
      )
      for r in raw["receivables"]
    ],
    payables=[
      CutoffPayable(
        id=p["id"],
        reference=p["reference"],
        outstanding=_to_float(p["outstanding"]),
        vat=_to_float(p["vat"]),
        net_by_account=[{"account": b["account"], "amount": _to_float(b["amount"])} for b in p["netByAccount"]],
        reverse_charge=p["reverseCharge"],
        reverse_charge_groups=[
          {**g, "rate": _to_float(g["rate"]), "base": _to_float(g["base"]), "nonBasisBase": _to_float(g["nonBasisBase"])} for g in p["reverseChargeGroups"]
        ]
        if "reverseChargeGroups" in p
        else None,
      )
      for p in raw["payables"]
    ],
    unknown_vat_treatment=list(raw["unknownVatTreatment"]),
    stray_vat_on_zero_rate=list(raw["strayVatOnZeroRate"]),
    undated_settlements=list(raw["undatedSettlements"]),
  )


def _fingerprint(raw: dict[str, Any], entity_type: str, period_end: str) -> str:
  collection = _collection(raw)
  lines = build_cutoff_lines(collection.receivables, collection.payables, entity_type)
  return cutoff_preview_fingerprint(collection=collection, lines=lines, entity_type=entity_type, period_end=period_end)


def test_build_cutoff_note_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(build_cutoff_note, parity_fixture("bookkeeping/api10_build_cutoff_note.expected.json.gz"))


def test_cutoff_preview_fingerprint_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(_fingerprint, parity_fixture("bookkeeping/api10_cutoff_preview_fingerprint.expected.json.gz"))
