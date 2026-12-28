# ruff: noqa: E501 (the Swedish blocker messages are statutory text, kept whole)
"""Skattereduktion för grön teknik: what the payout claim for one invoice is (port of
src/lib/invoices/gron-teknik-claim.ts, ported early by invoicing.api.02).

The payout is requested in Skatteverkets e-tjänst "Grön teknik: företag" with a Begaran file. This evaluates a paid invoice against the
rules that claim needs and returns exactly the figures an ärende asks for, the same ones gron_teknik_file emits; it emits no XML itself. One ärende per
installation type ("Endast en typ av installation kan anges per ärende"), so `installations` holds one entry per type.

Amounts, in SEK, every one in whole kronor with the öre dropped ("Uppgifter om belopp ska anges i hela krontal så att
öretal faller bort", SFS 2020:1066 5 §):
  - kostnad: the type's flagged lines incl. moms (9 § 4);
  - begart_belopp: the deduction the invoice credited for the type (the 1513 debit), never above the type's rate of the
    whole-krona kostnad (gron_teknik_claim_ceiling) and never above the rate's share of betalt_belopp (7 §);
  - betalt_belopp: the price less the deduction credited. It can be a krona below kostnad - begart_belopp;
  - ovrig_kostnad: the unflagged priced lines incl. moms, never negative.
A foreign-currency invoice is requested by hand in the e-tjänst: which rate converts it is not confirmed. Pure and deterministic; the
arithmetic runs on the TS's doubles and the blocker messages are Swedish (statutory surface).
"""

import math
from collections.abc import Callable, Mapping
from typing import Any

from api.common.format import intl_decimal
from api.common.js_json import js_number
from api.common.zod import js_trim
from api.currency.currency_utils import is_kronor_currency
from api.invoices.rot_rut_file import (
  is_deduction_line,
  is_past_request_deadline,
  num,
  read_claim_buyer,
  read_claim_payment,
  read_claim_property,
  read_claim_reclaim,
)
from api.invoices.rot_rut_rules import GRON_TEKNIK_MAX, GRON_TEKNIK_WORK_TYPES, deduction_sek_converter, gron_teknik_claim_ceiling, gron_teknik_work_type
from api.money import js_math_round, to_double, truncate_to_whole_kronor

GRON_TEKNIK_PROPERTY_MISSING = (
  "Grön teknik kräver fastighetsbeteckning, eller lägenhetsnummer och bostadsrättsföreningens organisationsnummer. Komplettera fakturan."
)


def _sek_line_total_incl_vat(line: Mapping[str, Any], to_sek: Callable[[float], float]) -> float:
  return to_sek(num(line.get("line_total"))) + to_sek(num(line.get("vat_amount")))


def _positive_hours(value: Any) -> float:
  """`typeof h === 'number' && h > 0 ? h : 0`."""
  if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
    return float(value)
  return 0.0


def evaluate_gron_teknik_claim(invoice: Mapping[str, Any], today: str | None = None) -> dict[str, Any]:
  """{ok: True, value: claim} or {ok: False, blocker} with the first reason that stops the claim."""

  def block(code: str, message: str) -> dict[str, Any]:
    return {
      "ok": False,
      "blocker": {"invoice_id": invoice["id"], "invoice_number": invoice.get("invoice_number"), "code": code, "message": message},
    }

  items = invoice.get("items") or []
  lines = [i for i in items if is_deduction_line(i, "gron_teknik")]
  hus_lines = [i for i in items if is_deduction_line(i, "rot") or is_deduction_line(i, "rut")]

  reclaim = read_claim_reclaim(invoice)
  if not reclaim["ok"]:
    return block(reclaim["code"], reclaim["message"])

  if not lines:
    return block(
      "NO_DEDUCTION_OF_TYPE",
      "Fakturans avdrag är ROT eller RUT: den begärs med en ROT- eller RUT-fil, inte som grön teknik."
      if hus_lines
      else "Fakturan har inga rader med grön teknik.",
    )
  if hus_lines:
    return block(
      "MIXED_DEDUCTION_TYPES",
      "Fakturan blandar grön teknik med ROT- eller RUT-rader. Skatteverket prövar dem i olika e-tjänster: dela upp i separata fakturor.",
    )

  # Same header/lines integrity rule as the HUS file.
  line_deduction_total = 0.0
  for line in lines:
    line_deduction_total += num(line.get("deduction_amount"))
  if line_deduction_total > 0 and num(invoice.get("deduction_total")) <= 0:
    return block(
      "DEDUCTION_TOTAL_MISSING",
      "Fakturan har rader med grön teknik men inget sparat avdragsbelopp: skattereduktionen är inte bokförd mot Skatteverket. Ett utkast kan redigeras direkt; en skickad eller betald faktura rättas med kreditfaktura och en ny faktura.",
    )

  payment = read_claim_payment(invoice, today)
  if not payment["ok"]:
    return block(payment["code"], payment["message"])
  paid_date = payment["value"]

  buyer = read_claim_buyer(invoice)
  if not buyer["ok"]:
    return block(buyer["code"], buyer["message"])

  # Group per installation type, in Skatteverket's list order.
  lines_by_type: dict[str, list[Mapping[str, Any]]] = {}
  for line in lines:
    work_type = line.get("work_type")
    code = js_trim(work_type) if isinstance(work_type, str) else ""
    if not code:
      return block("MISSING_WORK_TYPE", "Alla rader med grön teknik måste ha en typ av installation. Öppna fakturan och välj typ per rad.")
    if not gron_teknik_work_type(code):
      return block("INVALID_WORK_TYPE", f'Typen "{code}" är inte en installation för grön teknik enligt Skatteverkets filformat.')
    lines_by_type.setdefault(code, []).append(line)

  hours_by_type: dict[str, float] = {}
  for definition in GRON_TEKNIK_WORK_TYPES:
    type_lines = lines_by_type.get(definition["code"])
    if not type_lines:
      continue
    hours = 0.0
    for line in type_lines:
      hours += _positive_hours(line.get("labor_hours"))
    if hours <= 0:
      return block(
        "MISSING_HOURS",
        f"{definition['label']}: antal arbetade timmar saknas. Skatteverket kräver faktiskt antal timmar för varje installation, även vid fast pris.",
      )
    rounded = js_math_round(hours)
    if rounded < 1 or rounded > 999:
      return block("HOURS_OUT_OF_RANGE", f"Antal timmar för {definition['label']} måste vara 1-999 (är {js_number(rounded)}).")
    hours_by_type[definition["code"]] = rounded

  property_ = read_claim_property(lines, GRON_TEKNIK_PROPERTY_MISSING)
  if not property_["ok"]:
    return block(property_["code"], property_["message"])

  to_sek = deduction_sek_converter({"currency": invoice.get("currency"), "exchangeRate": invoice.get("exchange_rate")})
  if to_sek is None or not is_kronor_currency(invoice.get("currency")):
    return block(
      "FOREIGN_CURRENCY",
      f"Fakturan är utställd i {invoice.get('currency')}. Filen för grön teknik tar bara fakturor i kronor: begär den här fakturan för hand i Skatteverkets e-tjänst för grön teknik.",
    )

  installations: list[dict[str, Any]] = []
  for definition in GRON_TEKNIK_WORK_TYPES:
    type_lines = lines_by_type.get(definition["code"])
    if not type_lines:
      continue
    price = 0.0
    for line in type_lines:
      price += _sek_line_total_incl_vat(line, to_sek)
    credited = 0.0
    for line in type_lines:
      credited += to_sek(num(line.get("deduction_amount")))
    kostnad = to_double(truncate_to_whole_kronor(price))
    betalt = to_double(truncate_to_whole_kronor(price - credited))
    # 7 §: the payout is at most the rate's share of what the buyer paid (three seventeenths for solar cells at 15 %, the
    # same amount at 50 %).
    rate_bp = js_math_round(definition["percent"] * 10_000)
    share_of_paid = max(0.0, float(math.floor(betalt * rate_bp / (10_000 - rate_bp))))
    begart = min(to_double(truncate_to_whole_kronor(credited)), gron_teknik_claim_ceiling(definition["percent"], price), share_of_paid)
    if begart > betalt:
      return block(
        "DEDUCTION_EXCEEDS_PAYMENT",
        f"{definition['label']}: begärt belopp ({js_number(begart)} kr) överstiger vad kunden betalat för installationen ({js_number(betalt)} kr), och Skatteverket avslår. Kontrollera raderna med grön teknik.",
      )
    installations.append(
      {
        "work_type": definition["code"],
        "label": definition["label"],
        "antal_timmar": hours_by_type.get(definition["code"], 0.0),
        "kostnad": kostnad,
        "begart_belopp": begart,
        "betalt_belopp": betalt,
      }
    )

  begart_total = 0.0
  for installation in installations:
    begart_total += installation["begart_belopp"]
  if begart_total < 1:
    return block("ZERO_DEDUCTION", "Fakturans skattereduktion för grön teknik är 0 kr: det finns inget belopp att begära.")

  ovrig_sum = 0.0
  for line in items:
    if line.get("line_type") != "text" and not line.get("deduction_type"):
      ovrig_sum += _sek_line_total_incl_vat(line, to_sek)
  ovrig_kostnad = max(0.0, to_double(truncate_to_whole_kronor(ovrig_sum)))

  warnings: list[str] = []
  # The e-tjänst refuses the request itself above the ceiling.
  if begart_total > GRON_TEKNIK_MAX:
    warnings.append(
      f"Begärt belopp ({js_number(begart_total)} kr) överstiger årsmaximum {intl_decimal(GRON_TEKNIK_MAX)} kr per person och år för grön teknik, och e-tjänsten tar inte emot ett begärt belopp över gränsen. Begär högst köparens återstående utrymme; den överskjutande delen får kunden betala."
    )
  if today and is_past_request_deadline(paid_date, today):
    warnings.append(f"Betalningen ({paid_date}) har passerat sista dag för begäran (31 januari året efter betalningsåret). Skatteverket kan avslå.")

  return {
    "ok": True,
    "value": {
      "invoice_id": invoice["id"],
      "invoice_number": invoice.get("invoice_number"),
      "personnummer_last4": buyer["value"][-4:],
      "betalnings_datum": paid_date,
      "property": property_["value"],
      "installations": installations,
      "ovrig_kostnad": ovrig_kostnad,
      "begart_belopp": begart_total,
      "warnings": warnings,
    },
  }
