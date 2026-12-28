"""Trade with other EU countries as the momsdeklaration shows it (port of src/lib/reports/eu-trade.ts).

Helårsmoms is due earlier for a company that traded with other EU countries during the beskattningsår: an enskild firma 26
February instead of 12 May, an aktiebolag or förening the 26th of the second month after the year end instead of the
inkomstdeklaration date (swedish-accounting-compliance, references/skatteverket.md, reporting periods; swedish-vat
reference section 1). The company setting vat_has_eu_trade is a statement about the books, so the books can answer it:
these are the SKV 4700 boxes that hold intra-EU trade (swedish-vat reference sections 2.2, 2.3 and 7):

  purchases: 20 varor från annat EU-land, 21 tjänster från annat EU-land (huvudregeln), 37 mellanmans inköp vid
             trepartshandel;
  sales:     35 varor till annat EU-land, 38 mellanmans försäljning vid trepartshandel, 39 tjänster till annat EU-land
             (huvudregeln).

Rutor 22 (tjänster utanför EU), 36 (export) and 50 (import) are trade outside the EU and rutor 23-24 and 41 domestic
reverse charge: none counts. Purchases count as well as sales, as the settings page has always said ("Köp eller
försäljning inom EU påverkar datumet för årsmoms"); a wrong "yes" only moves the date earlier, a wrong "no" makes the
filing late.
"""

from collections.abc import Mapping, Sequence
from typing import Any, TypedDict

from api.common.format import format_amount

EU_TRADE_PURCHASE_RUTOR = ("ruta20", "ruta21", "ruta37")
EU_TRADE_SALES_RUTOR = ("ruta35", "ruta38", "ruta39")


class EuTradeBox(TypedDict):
  ruta: str
  """Two-digit ruta number, e.g. '21'."""
  amount: Any
  """The ruta's öre value as the declaration projects it."""


class EuTradeInRutor(TypedDict):
  purchases: list[EuTradeBox]
  sales: list[EuTradeBox]


def _boxes(rutor: Mapping[str, Any], keys: Sequence[str]) -> list[EuTradeBox]:
  return [{"ruta": key[4:], "amount": rutor[key]} for key in keys if rutor.get(key)]


def eu_trade_in_rutor(rutor: Mapping[str, Any]) -> EuTradeInRutor:
  """euTradeInRutor: the EU-trade boxes with an amount in these rutor, purchases and sales apart."""
  return {"purchases": _boxes(rutor, EU_TRADE_PURCHASE_RUTOR), "sales": _boxes(rutor, EU_TRADE_SALES_RUTOR)}


def has_eu_trade(rutor: Mapping[str, Any]) -> bool:
  """hasEuTrade: True when any EU-trade box carries an amount."""
  found = eu_trade_in_rutor(rutor)
  return bool(found["purchases"] or found["sales"])


def helarsmoms_has_eu_trade(setting: bool | None, books_show_eu_trade: bool) -> bool:
  """helarsmomsHasEuTrade: whether a helårsmoms period has the earlier EU-trade due date: the company says it trades with
  other EU countries (vat_has_eu_trade), or the räkenskapsår's own rutor show it. The deadline list, the payment day and
  the VAT close check all read this one rule (crm#1171)."""
  return setting is True or books_show_eu_trade


def format_eu_trade_boxes(found: EuTradeInRutor) -> str:
  """formatEuTradeBoxes: "ruta 21: 448,41 kr, ruta 39: 1 200,00 kr", for a finding message."""
  boxes = sorted([*found["purchases"], *found["sales"]], key=lambda box: box["ruta"])
  return ", ".join(f"ruta {box['ruta']}: {format_amount(box['amount'])} kr" for box in boxes)
