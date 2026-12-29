"""The aktiebok as CSV (port of src/lib/bolaget/csv.ts): semicolon-separated with a BOM, so Excel in a Swedish locale opens it in
columns with å, ä and ö intact. Three views of the same printout data (pdf_data.py): every share range in numerical order, the
holders with capital and votes, and the dated history. Pure."""

import re
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal

from api.common.js_json import js_number
from api.money import Number, to_double

type AktiebokCsvView = Literal["shares", "holders", "history"]
type _Value = str | int | float | Decimal | bool | None


def _field(value: _Value) -> str:
  if value is None:
    return ""
  if isinstance(value, bool):
    text = "Ja" if value else "Nej"
  else:
    text = value if isinstance(value, str) else js_number(to_double(value))
  # A leading =, +, - or @ would run as a formula in a spreadsheet.
  safe = f"'{text}" if re.match(r"[=+\-@]", text) and not re.match(r"-?[0-9]", text) else text
  return f'"{safe.replace(chr(34), chr(34) * 2)}"' if re.search(r'[;"\n\r]', safe) else safe


def _decimal(n: Number) -> str:
  return js_number(to_double(n)).replace(".", ",", 1)


def _lines(rows: Sequence[Sequence[_Value]]) -> str:
  return "\ufeff" + "\r\n".join(";".join(_field(value) for value in row) for row in rows) + "\r\n"


def aktiebok_csv(data: Mapping[str, Any], view: AktiebokCsvView) -> str:
  if view == "holders":
    holders = [
      [h["name"], h["identity"], h["shares"], _decimal(h["votes"]), _decimal(h["capital_pct"]), _decimal(h["votes_pct"]), h["board_flag"]]
      for h in data["holders"]
    ]
    return _lines([["Ägare", "Person-/orgnr", "Aktier", "Röster", "Kapital %", "Röster %", "Styrelse/VD"], *holders])
  if view == "history":
    history = [[h["event_number"], h["event_date"], h["entered_on"], h["kind_label"], h["text"], h["voided"]] for h in data["history"]]
    return _lines([["Nr", "Datum", "Införd", "Typ", "Anteckning", "Rättad"], *history])
  shares = [
    [
      r["range_start"],
      r["range_end"],
      r["count"],
      r["class_code"],
      r["holder_name"],
      r["identity"],
      r["address"],
      "Nej" if r["aktiebrev"] is None else r["aktiebrev"],
      "; ".join(r["notes"]),
      r["board_flag"],
    ]
    for r in data["rows"]
  ]
  header = ["Aktienummer från", "Aktienummer till", "Antal", "Serie", "Ägare", "Person-/orgnr", "Postadress", "Aktiebrev", "Anteckningar", "Styrelse/VD"]
  return _lines([header, *shares])
