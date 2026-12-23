# ruff: noqa: E501 (the Swedish blocker messages are statutory text, kept whole)
"""Begäran om utbetalning: rot & rut, Skatteverkets husavdragstjänst (port of src/lib/invoices/rot-rut-file.ts,
ported early by invoicing.api.02).

Generates the HUS XML file (schema V6) that is uploaded manually on Skatteverkets e-tjänst "Rot och rut: företag" ->
"Begär utbetalning via fil". There is no submission API: the upload and the signature stay with the user.

ROT and RUT only. Skattereduktion för grön teknik is requested in its own e-tjänst with its own file
(gron_teknik_file), so a grön teknik line never enters this file: evaluate_invoice_for_file refuses it with a pointer.

Hard schema facts honoured here:
  - Rot and rut never mix in one file (RotBegaran | HushallBegaran): one file per deduction type.
  - Every amount is whole kronor (xs:long), PrisForArbete at least 2. Kronor is the only unit the schema can express,
    so a foreign-currency invoice is translated to SEK with its booking rate BEFORE rounding (the conversion the
    ledger used for the BAS 1513 debit); an invoice without a usable rate is blocked rather than guessed at.
  - Kopare is a 12-digit personnummer; NamnPaBegaran is 1-16 characters.
  - Element order inside an ärende is fixed: base fields, then (rot only) property fields, then UtfortArbete.
  - Ovrigkostnad is mandatory once UtfortArbete reports hours or material; materials live on non-deduction rows, so
    0 is emitted.

Everything here is pure and deterministic: the caller passes the invoices (PostgREST JSON: numbers are doubles) and
`today`; blockers are named per invoice, never guessed. The arithmetic runs on the TS's doubles. File content stays
Swedish (statutory surface).
"""

import math
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from api.common.js_error import js_slice
from api.common.js_json import js_number
from api.common.port_stub import PortStub
from api.common.xml import escape_xml
from api.common.zod import js_trim
from api.invoices.customer_share import invoice_customer_outstanding
from api.invoices.rot_rut_rules import SCHABLON_WORK_TYPES, deduction_sek_converter
from api.money import js_math_round, to_double, truncate_to_whole_kronor
from api.salary import service as salary_service

ROOT_NS = "http://xmls.skatteverket.se/se/skatteverket/ht/begaran/6.0"
KOMPONENT_NS = "http://xmls.skatteverket.se/se/skatteverket/ht/komponent/begaran/6.0"

_NON_DIGITS = re.compile(r"[^0-9]")


def _schablon(code: str) -> bool:
  return code in SCHABLON_WORK_TYPES


# work_type code -> XSD element. Order = the XSD sequence order, which is also the emission order inside
# UtfortArbete. Schablon services are reported as <Utfort>true</Utfort>: no hours, no material.
WORK_TYPE_ELEMENTS: dict[str, tuple[dict[str, Any], ...]] = {
  "rot": (
    {"code": "BYGG", "element": "Bygg"},
    {"code": "EL", "element": "El"},
    {"code": "GLAS_PLAT", "element": "GlasPlatarbete"},
    {"code": "MARK_DRAN", "element": "MarkDraneringarbete"},
    {"code": "MURNING", "element": "Murning"},
    {"code": "MALNING", "element": "MalningTapetsering"},
    {"code": "VVS", "element": "Vvs"},
  ),
  "rut": (
    {"code": "STAD", "element": "Stadning"},
    {"code": "KLAD", "element": "KladOchTextilvard"},
    {"code": "SNOSKOTTNING", "element": "Snoskottning"},
    {"code": "TRADGARD", "element": "Tradgardsarbete"},
    {"code": "BARNPASS", "element": "Barnpassning"},
    {"code": "PERSONLIG_OMS", "element": "Personligomsorg"},
    {"code": "FLYTT", "element": "Flyttjanster"},
    {"code": "IT", "element": "ItTjanster"},
    {"code": "REPARATION", "element": "ReparationAvVitvaror"},
    {"code": "MOBLERING", "element": "Moblering"},
    {"code": "TILLSYN", "element": "TillsynAvBostad"},
    {"code": "TRANSPORT", "element": "TransportTillForsaljning", "schablon": _schablon("TRANSPORT")},
    {"code": "TVATT", "element": "TvattVidTvattinrattning", "schablon": _schablon("TVATT")},
  ),
}

# A claim step: {"ok": True, "value": ...} or {"ok": False, "code": ..., "message": ...}.
type ClaimStep = dict[str, Any]


def num(value: Any) -> float:
  """`value ?? 0` as the JS number."""
  return to_double(value) if value is not None else 0.0


def _whole(x: Any) -> float:
  """A whole-kronor amount as the JS number (truncate_to_whole_kronor answers a Decimal)."""
  return to_double(x)


def is_deduction_line(item: Mapping[str, Any], type_: str) -> bool:
  """A priced line flagged with `type_`: text rows never carry a claim."""
  return item.get("deduction_type") == type_ and item.get("line_type") != "text"


def normalize_brf_org_nr(raw: str) -> str | None:
  """A BRF orgnr in the 12-digit form Skatteverkets exempel uses (sekelsiffra 16 + 10-digit orgnr), or None."""
  digits = _NON_DIGITS.sub("", raw)
  # A 12-digit orgnr must carry sekelsiffra 16 (juridisk person).
  if len(digits) == 12:
    return digits if digits.startswith("16") else None
  if len(digits) == 10:
    return f"16{digits}"
  return None


def _fail(code: str, message: str) -> ClaimStep:
  return {"ok": False, "code": code, "message": message}


def read_claim_reclaim(invoice: Mapping[str, Any]) -> ClaimStep:
  """Skatteverket refused (part of) the deduction and the refused share was booked back onto the customer: a new
  begäran for the same kronor would be a double collection until the reclaim voucher is reversed."""
  if num(invoice.get("deduction_reclaimed_total")) > 0:
    return _fail(
      "DEDUCTION_RECLAIMED",
      "Skatteverket har nekat avdraget och det nekade beloppet är bokfört som kundfordran. Fakturan kan inte begäras igen så länge den bokningen står.",
    )
  return {"ok": True, "value": None}


def read_claim_payment(invoice: Mapping[str, Any], today: str | None = None) -> ClaimStep:
  """The payment date a claim reports, once the BUYER has paid their share. The outstanding customer share is derived
  from the header (customer_share), never read off remaining_amount; a partially_paid invoice whose customer share is
  fully paid is accepted. Amounts are invoice currency."""
  from api.common.format import intl_decimal

  outstanding = invoice_customer_outstanding(invoice, invoice.get("paid_amount") if invoice.get("paid_amount") is not None else 0)
  status = invoice.get("status")
  customer_share_paid = status == "paid" or (status == "partially_paid" and outstanding <= 0)
  if not customer_share_paid:
    if status == "partially_paid":
      currency_label = (invoice.get("currency") if invoice.get("currency") is not None else "SEK").upper()
      amount = intl_decimal(outstanding, minimum_fraction_digits=2, maximum_fraction_digits=2)
      return _fail(
        "NOT_PAID",
        f"Fakturan är delbetald: {amount} {'kr' if currency_label == 'SEK' else currency_label} av kundens del återstår innan utbetalning kan begäras.",
      )
    return _fail("NOT_PAID", "Kunden måste ha betalat sin del av fakturan innan utbetalning kan begäras.")
  paid_at = invoice.get("paid_at")
  paid_date = js_slice(str(paid_at), 10) if paid_at else None
  if not paid_date:
    return _fail("MISSING_PAYMENT_DATE", "Fakturan saknar betalningsdatum.")
  if today and paid_date > today:
    return _fail(
      "FUTURE_PAYMENT_DATE",
      f"Fakturans betalningsdatum ({paid_date}) ligger i framtiden och kan inte skickas till Skatteverket ännu.",
    )
  return {"ok": True, "value": paid_date}


def file_faktura_nr(invoice_number: Any) -> str | None:
  """The FakturaNr a begäran file states for an invoice: both schemas take at most 20 characters. The beslut import
  matches Skatteverket's fakturanummer against this, not the full invoice number."""
  return js_slice(str(invoice_number), 20) if invoice_number else None


def read_claim_buyer(invoice: Mapping[str, Any]) -> ClaimStep:
  """The buyer (Kopare) as the 12-digit personnummer a claim reports."""
  encrypted = invoice.get("deduction_personnummer_encrypted")
  if not encrypted:
    return _fail("MISSING_PERSONNUMMER", "Fakturan saknar köparens personnummer.")
  try:
    kopare = _NON_DIGITS.sub("", salary_service.decrypt_personnummer(encrypted))
  except PortStub:
    raise
  except Exception:
    return _fail("PERSONNUMMER_UNREADABLE", "Köparens personnummer kunde inte läsas: öppna fakturautkastet och ange det igen.")
  if len(kopare) != 12:
    return _fail("PERSONNUMMER_UNREADABLE", "Köparens personnummer är inte 12 siffror.")
  return {"ok": True, "value": kopare}


def _first_trimmed(lines: Sequence[Mapping[str, Any]], key: str) -> str | None:
  """`lines.map((l) => l[key]?.trim()).find(Boolean) ?? null`."""
  for line in lines:
    value = line.get(key)
    if isinstance(value, str) and js_trim(value):
      return js_trim(value)
  return None


def read_claim_property(lines: Sequence[Mapping[str, Any]], missing_message: str) -> ClaimStep:
  """Where the work was done, read off the claim's lines: fastighetsbeteckning, or lägenhetsnummer + BRF orgnr, within
  Skatteverket's lengths (Fastighetsbeteckning max 40, LagenhetsNr max 25)."""
  fastighet = _first_trimmed(lines, "housing_designation")
  lagenhet = _first_trimmed(lines, "apartment_number")
  brf_raw = _first_trimmed(lines, "brf_org_number")

  if brf_raw and lagenhet:
    brf = normalize_brf_org_nr(brf_raw)
    if not brf:
      return _fail("INVALID_BRF_ORGNR", f'Föreningens organisationsnummer "{brf_raw}" är ogiltigt (10 eller 12 siffror krävs).')
    if len(lagenhet.encode("utf-16-le", "surrogatepass")) // 2 > 25:
      return _fail("PROPERTY_TOO_LONG", "Lägenhetsnumret är längre än 25 tecken.")
    return {"ok": True, "value": {"lagenhetsNr": lagenhet, "brfOrgNr": brf}}
  if fastighet:
    if len(fastighet.encode("utf-16-le", "surrogatepass")) // 2 > 40:
      return _fail("PROPERTY_TOO_LONG", "Fastighetsbeteckningen är längre än 40 tecken (Skatteverkets maxlängd).")
    return {"ok": True, "value": {"fastighet": fastighet}}
  return _fail("MISSING_PROPERTY", missing_message)


GRON_TEKNIK_ELSEWHERE = "Fakturans skattereduktion är grön teknik: den begärs med en fil för grön teknik, inte med en ROT- eller RUT-fil."


def _blocker(invoice: Mapping[str, Any], code: str, message: str) -> dict[str, Any]:
  return {
    "ok": False,
    "blocker": {"invoice_id": invoice["id"], "invoice_number": invoice.get("invoice_number"), "code": code, "message": message},
  }


def evaluate_invoice_for_file(type_: str, invoice: Mapping[str, Any], today: str | None = None) -> dict[str, Any]:
  """One invoice against the file rules for `type_`: {ok: True, value: evaluated ärende} or {ok: False, blocker} with
  the FIRST blocker hit. The eligible list uses exactly this, so what it approves the file accepts."""

  def block(code: str, message: str) -> dict[str, Any]:
    return _blocker(invoice, code, message)

  items = invoice.get("items") or []
  type_lines = [i for i in items if is_deduction_line(i, type_)]
  other_type = "rut" if type_ == "rot" else "rot"

  reclaim = read_claim_reclaim(invoice)
  if not reclaim["ok"]:
    return block(reclaim["code"], reclaim["message"])
  other_lines = [i for i in items if is_deduction_line(i, other_type)]
  gron_teknik_lines = [i for i in items if is_deduction_line(i, "gron_teknik")]

  if not type_lines:
    if gron_teknik_lines:
      return block("NO_DEDUCTION_OF_TYPE", GRON_TEKNIK_ELSEWHERE)
    if other_lines:
      return block(
        "NO_DEDUCTION_OF_TYPE",
        f"Fakturans avdrag är {other_type.upper()}: fakturan hanteras under {other_type.upper()}, inte {type_.upper()}.",
      )
    return block("NO_DEDUCTION_OF_TYPE", f"Fakturan har inga {type_.upper()}-rader.")
  if other_lines:
    return block(
      "MIXED_DEDUCTION_TYPES",
      "Fakturan blandar ROT- och RUT-rader. Skatteverket tillåter inte båda i samma fil: dela upp i separata fakturor.",
    )
  if gron_teknik_lines:
    return block(
      "MIXED_DEDUCTION_TYPES",
      "Fakturan blandar ROT/RUT-rader med grön teknik. Grön teknik begärs med en egen fil: dela upp i separata fakturor.",
    )

  # Header/lines integrity: the lines claim a deduction the header never recorded, so it was never booked to 1513.
  line_deduction_total = 0.0
  for line in type_lines:
    line_deduction_total += num(line.get("deduction_amount"))
  if line_deduction_total > 0 and num(invoice.get("deduction_total")) <= 0:
    return block(
      "DEDUCTION_TOTAL_MISSING",
      "Fakturan har ROT/RUT-rader men inget sparat avdragsbelopp: avdraget är inte bokfört mot Skatteverket. Ett utkast kan redigeras direkt; en skickad eller betald faktura rättas med kreditfaktura och en ny faktura. Kontakta supporten om ingen av vägarna fungerar.",
    )

  payment = read_claim_payment(invoice, today)
  if not payment["ok"]:
    return block(payment["code"], payment["message"])
  paid_date = payment["value"]

  buyer = read_claim_buyer(invoice)
  if not buyer["ok"]:
    return block(buyer["code"], buyer["message"])
  kopare = buyer["value"]

  # Hours per work type, in XSD element order.
  element_map = WORK_TYPE_ELEMENTS[type_]
  hours_by_code: dict[str, float] = {}
  for line in type_lines:
    code = line.get("work_type") if line.get("work_type") is not None else ""
    if not code:
      return block("MISSING_WORK_TYPE", "Alla ROT/RUT-rader måste ha en arbetstyp. Öppna fakturan och välj arbetstyp per rad.")
    definition = next((e for e in element_map if e["code"] == code), None)
    if definition is None:
      return block("INVALID_WORK_TYPE", f'Arbetstypen "{code}" är inte giltig för {type_.upper()} enligt Skatteverkets filformat.')
    if not definition.get("schablon"):
      hours = num(line.get("labor_hours"))
      if hours <= 0:
        return block("MISSING_HOURS", "Alla ROT/RUT-rader måste ha antal arbetstimmar (schablontjänster undantagna).")
      hours_by_code[code] = hours_by_code.get(code, 0.0) + hours
    else:
      hours_by_code[code] = hours_by_code.get(code, 0.0)

  work: list[dict[str, Any]] = []
  for definition in element_map:
    if definition["code"] not in hours_by_code:
      continue
    hours = js_math_round(hours_by_code[definition["code"]])
    if not definition.get("schablon") and (hours < 1 or hours > 999):
      return block("HOURS_OUT_OF_RANGE", f"Antal timmar för {definition['element']} måste vara 1-999 (är {js_number(hours)}).")
    work.append({"element": definition["element"], "schablon": definition.get("schablon") is True, "hours": hours})

  # Property info (rot only), read off the rot lines (stamped there at save time).
  property_: dict[str, Any] | None = None
  if type_ == "rot":
    read = read_claim_property(type_lines, "ROT kräver fastighetsbeteckning eller lägenhetsnummer + föreningens orgnr. Komplettera fakturan.")
    if not read["ok"]:
      return block(read["code"], read["message"])
    property_ = read["value"]

  # Amounts: whole kronor, in SEK. A foreign invoice translates with its booking rate before rounding, per amount
  # (öre-rounded) exactly like the ledger's per-item 1513 debit; without a usable rate it is refused.
  to_sek: Callable[[float], float] | None = deduction_sek_converter({"currency": invoice.get("currency"), "exchangeRate": invoice.get("exchange_rate")})
  if to_sek is None:
    return block(
      "MISSING_EXCHANGE_RATE",
      f"Fakturan är utställd i {invoice.get('currency')} men saknar växelkurs. Begäran om utbetalning anges alltid i hela kronor: komplettera fakturans växelkurs innan filen skapas.",
    )

  # PrisForArbete = arbetskostnad inkl moms for the flagged lines; BegartBelopp mirrors the deduction the invoice
  # credited (1513); BetaltBelopp = what the buyer paid for the work. Each drops its öre: "Uppgifter om belopp ska anges
  # i hela krontal så att öretal faller bort" (lag 2009:194, 5 §). Betalt is not pris - begärt: a credit with öre (a
  # foreign invoice) would state a krona never paid. Begärt + betalt never exceeds PrisForArbete, as the e-tjänst requires.
  pris_sum = 0.0
  for line in type_lines:
    pris_sum = pris_sum + to_sek(num(line.get("line_total"))) + to_sek(num(line.get("vat_amount")))
  pris_for_arbete = _whole(truncate_to_whole_kronor(pris_sum))
  begart_sum = 0.0
  for line in type_lines:
    begart_sum = begart_sum + to_sek(num(line.get("deduction_amount")))
  begart_belopp = _whole(truncate_to_whole_kronor(begart_sum))
  betalt_belopp = _whole(truncate_to_whole_kronor(pris_sum - begart_sum))
  if pris_for_arbete < 2:
    return block("PRICE_BELOW_MINIMUM", "Arbetskostnaden måste vara minst 2 kr (Skatteverkets filformat).")
  if begart_belopp < 1:
    return block("ZERO_DEDUCTION", "Fakturans ROT/RUT-avdrag är 0 kr: det finns inget belopp att begära.")
  # With both floored this only catches corrupted deduction data (BetaltBelopp could even go negative).
  if begart_belopp > betalt_belopp:
    return block(
      "DEDUCTION_EXCEEDS_PAYMENT",
      f"Begärt belopp ({js_number(begart_belopp)} kr) överstiger vad kunden betalat för arbetet ({js_number(betalt_belopp)} kr): Skatteverket avslår. Kontrollera avdragsraderna.",
    )

  invoice_number = invoice.get("invoice_number")
  return {
    "ok": True,
    "value": {
      "arende": {
        "invoice_id": invoice["id"],
        "invoice_number": invoice_number,
        "personnummer_last4": kopare[-4:],
        "betalnings_datum": paid_date,
        "pris_for_arbete": pris_for_arbete,
        "betalt_belopp": betalt_belopp,
        "begart_belopp": begart_belopp,
      },
      "kopare": kopare,
      "fakturaNr": file_faktura_nr(invoice_number),
      "property": property_,
      "work": work,
    },
  }


def is_past_request_deadline(paid_date: str, today: str) -> bool:
  """The 31 January deadline: a begäran must reach Skatteverket no later than 31 January the year AFTER the buyer
  paid. True when `paid_date`'s window has closed as of `today` (both YYYY-MM-DD)."""
  paid_year = _js_number_of(paid_date[:4])
  deadline = f"{js_number(paid_year + 1)}-01-31"
  return today > deadline


def _js_number_of(text: str) -> float:
  """`Number(text)` for the year digits (NaN for anything that is not a number)."""
  try:
    return float(text) if text.strip() else 0.0
  except ValueError:
    return math.nan


def build_rot_rut_file(*, type_: str, name: str, invoices: Sequence[Mapping[str, Any]], today: str) -> dict[str, Any]:
  """The HUS begäran for `invoices`: {xml (None when nothing passed), file_name, arenden, blockers, warnings,
  requested_total}. One payment year per file, at most 100 ärenden."""
  arenden: list[dict[str, Any]] = []
  evaluated: list[dict[str, Any]] = []
  blockers: list[dict[str, Any]] = []
  warnings: list[str] = []

  for invoice in invoices:
    result = evaluate_invoice_for_file(type_, invoice, today)
    if not result["ok"]:
      blockers.append(result["blocker"])
      continue
    value = result["value"]
    payment_year = value["arende"]["betalnings_datum"][:4]
    file_payment_year = evaluated[0]["arende"]["betalnings_datum"][:4] if evaluated else None
    if file_payment_year and payment_year != file_payment_year:
      blockers.append(
        {
          "invoice_id": invoice["id"],
          "invoice_number": invoice.get("invoice_number"),
          "code": "MIXED_PAYMENT_YEARS",
          "message": f"Fakturan betalades {payment_year}, men filen innehåller redan betalningar från {file_payment_year}. Skatteverket kräver en separat fil per betalningsår.",
        }
      )
      continue
    if len(evaluated) >= 100:
      blockers.append(
        {
          "invoice_id": invoice["id"],
          "invoice_number": invoice.get("invoice_number"),
          "code": "TOO_MANY_CASES",
          "message": "Skatteverket tillåter högst 100 ärenden per fil. Skapa ytterligare en fil för resten.",
        }
      )
      continue
    evaluated.append(value)
    arenden.append(value["arende"])
    if is_past_request_deadline(value["arende"]["betalnings_datum"], today):
      label = value["arende"]["invoice_number"] if value["arende"]["invoice_number"] is not None else value["arende"]["invoice_id"]
      warnings.append(
        f"Faktura {label}: betalningen ({value['arende']['betalnings_datum']}) har passerat sista begäransdatum (31 januari året efter betalningsåret). Skatteverket kan avslå."
      )

  file_name = f"{type_}_begaran_{today}.xml"

  if not evaluated:
    return {"xml": None, "file_name": file_name, "arenden": arenden, "blockers": blockers, "warnings": warnings, "requested_total": 0}

  escaped_name = escape_xml(js_slice(name, 16))
  wrapper = "RotBegaran" if type_ == "rot" else "HushallBegaran"

  lines: list[str] = [
    '<?xml version="1.0" encoding="UTF-8"?>',
    f'<ns1:Begaran xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xmlns:ns1="{ROOT_NS}" xmlns:ns2="{KOMPONENT_NS}">',
    f"\t<ns2:NamnPaBegaran>{escaped_name}</ns2:NamnPaBegaran>",
    f"\t<ns2:{wrapper}>",
  ]

  for ev in evaluated:
    arende = ev["arende"]
    lines.append("\t\t<ns2:Arenden>")
    lines.append(f"\t\t\t<ns2:Kopare>{ev['kopare']}</ns2:Kopare>")
    lines.append(f"\t\t\t<ns2:BetalningsDatum>{arende['betalnings_datum']}</ns2:BetalningsDatum>")
    lines.append(f"\t\t\t<ns2:PrisForArbete>{js_number(arende['pris_for_arbete'])}</ns2:PrisForArbete>")
    lines.append(f"\t\t\t<ns2:BetaltBelopp>{js_number(arende['betalt_belopp'])}</ns2:BetaltBelopp>")
    lines.append(f"\t\t\t<ns2:BegartBelopp>{js_number(arende['begart_belopp'])}</ns2:BegartBelopp>")
    if ev["fakturaNr"]:
      lines.append(f"\t\t\t<ns2:FakturaNr>{escape_xml(ev['fakturaNr'])}</ns2:FakturaNr>")
    # Mandatory when UtfortArbete reports hours; övriga kostnader are booked outside the deduction rows.
    lines.append("\t\t\t<ns2:Ovrigkostnad>0</ns2:Ovrigkostnad>")
    prop = ev["property"] or {}
    if prop.get("fastighet"):
      lines.append(f"\t\t\t<ns2:Fastighetsbeteckning>{escape_xml(prop['fastighet'])}</ns2:Fastighetsbeteckning>")
    if prop.get("lagenhetsNr"):
      lines.append(f"\t\t\t<ns2:LagenhetsNr>{escape_xml(prop['lagenhetsNr'])}</ns2:LagenhetsNr>")
      lines.append(f"\t\t\t<ns2:BrfOrgNr>{prop['brfOrgNr']}</ns2:BrfOrgNr>")
    if ev["work"]:
      lines.append("\t\t\t<ns2:UtfortArbete>")
      for w in ev["work"]:
        lines.append(f"\t\t\t\t<ns2:{w['element']}>")
        if w["schablon"]:
          lines.append("\t\t\t\t\t<ns2:Utfort>true</ns2:Utfort>")
        else:
          lines.append(f"\t\t\t\t\t<ns2:AntalTimmar>{js_number(w['hours'])}</ns2:AntalTimmar>")
          # Materials are invoiced on non-deduction rows: the file reports 0 (the XSD requires the element).
          lines.append("\t\t\t\t\t<ns2:Materialkostnad>0</ns2:Materialkostnad>")
        lines.append(f"\t\t\t\t</ns2:{w['element']}>")
      lines.append("\t\t\t</ns2:UtfortArbete>")
    lines.append("\t\t</ns2:Arenden>")

  lines.append(f"\t</ns2:{wrapper}>")
  lines.append("</ns1:Begaran>")

  requested_total = 0.0
  for arende in arenden:
    requested_total += arende["begart_belopp"]

  return {"xml": "\n".join(lines), "file_name": file_name, "arenden": arenden, "blockers": blockers, "warnings": warnings, "requested_total": requested_total}
