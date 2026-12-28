# ruff: noqa: E501 (the Swedish blocker messages are statutory text, kept whole)
"""Begäran om utbetalning: grön teknik, Skatteverkets e-tjänst "Grön teknik: företag" -> begär utbetalning via fil (port of
src/lib/invoices/gron-teknik-file.ts, ported early by invoicing.delta.05).

Generates the Begaran file, schema V1, for paid grön teknik invoices. As with the HUS file there is no submission API: the
user uploads the file and signs the request at Skatteverket.

Schema (Skatteverket, "XML-schema för grön teknik", V1, read 2026-11-23): namespace
http://xmls.skatteverket.se/se/skatteverket/skattered/begaran/1.0, one namespace, elementFormDefault qualified. Begaran:
NamnPaBegaran (token, 1-16), TypAvBegaran (GRON_TEKNIK), Utforare (the company's org number), Arende 1..n. Arende, in this
order: FakturaNr? (max 20), Kopare, Fastighet? (Fastighetsbeteckning? max 40, LagenhetsNr? max 25, BrfOrgNr?),
UtfortArbete* (TypAvUtfortArbete, AntalTimmar? 0-999, Kostnad?), OvrigKostnad?, Betalningsdatum, Arbetskostnad? ("Anges
endast för arbete av typen rot eller rut": never emitted), BetaltBelopp, BegartBelopp. Every amount is whole kronor.

Rules from Skatteverket's "Regler för att importera fil till grön teknik" that shape the file:
  - "Endast en typ av installation kan anges per ärende": solar panels and a battery are two ärenden.
  - "Maximalt antal köpare är 100 st." and V1.1 caps Arende at 100: at most 100 ärenden per file.
  - "Betalningsdatum för samtliga köpare ska vara inom samma betalningsår": one payment year per file.
  - Utforare is the company's own 12-digit identity (company_redovisare).

Version 1.1 (from 1 January 2027, prop. 2025/26:282) adds the mandatory Underentreprenor and Bemanningsforetag. Skatteverket
accepts older versions with those answered by hand in the e-tjänst, so V1 is emitted until Fortknox knows the two answers.

The figures are evaluate_gron_teknik_claim's, the same the eligible list shows. Pure and deterministic.
"""

from collections.abc import Mapping, Sequence
from typing import Any

from api.common.js_error import js_slice
from api.common.js_json import js_number
from api.common.xml import escape_xml
from api.invoices.gron_teknik_claim import evaluate_gron_teknik_claim
from api.invoices.rot_rut_file import file_faktura_nr, read_claim_buyer

NAMESPACE = "http://xmls.skatteverket.se/se/skatteverket/skattered/begaran/1.0"

GRON_TEKNIK_MAX_ARENDEN_PER_FILE = 100


def _arende_xml(claim: Mapping[str, Any], installation: Mapping[str, Any], *, faktura_nr: str | None, kopare: str, ovrig_kostnad: float) -> list[str]:
  xml = ["\t<Arende>"]
  if faktura_nr:
    xml.append(f"\t\t<FakturaNr>{escape_xml(faktura_nr)}</FakturaNr>")
  xml.append(f"\t\t<Kopare>{kopare}</Kopare>")
  xml.append("\t\t<Fastighet>")
  property_ = claim["property"]
  if property_.get("fastighet"):
    xml.append(f"\t\t\t<Fastighetsbeteckning>{escape_xml(property_['fastighet'])}</Fastighetsbeteckning>")
  else:
    xml.append(f"\t\t\t<LagenhetsNr>{escape_xml(property_.get('lagenhetsNr') or '')}</LagenhetsNr>")
    xml.append(f"\t\t\t<BrfOrgNr>{property_.get('brfOrgNr') or ''}</BrfOrgNr>")
  xml.append("\t\t</Fastighet>")
  xml.append("\t\t<UtfortArbete>")
  xml.append(f"\t\t\t<TypAvUtfortArbete>{installation['work_type']}</TypAvUtfortArbete>")
  xml.append(f"\t\t\t<AntalTimmar>{js_number(installation['antal_timmar'])}</AntalTimmar>")
  xml.append(f"\t\t\t<Kostnad>{js_number(installation['kostnad'])}</Kostnad>")
  xml.append("\t\t</UtfortArbete>")
  xml.append(f"\t\t<OvrigKostnad>{js_number(ovrig_kostnad)}</OvrigKostnad>")
  xml.append(f"\t\t<Betalningsdatum>{claim['betalnings_datum']}</Betalningsdatum>")
  xml.append(f"\t\t<BetaltBelopp>{js_number(installation['betalt_belopp'])}</BetaltBelopp>")
  xml.append(f"\t\t<BegartBelopp>{js_number(installation['begart_belopp'])}</BegartBelopp>")
  xml.append("\t</Arende>")
  return xml


def build_gron_teknik_file(*, name: str, utforare: str, invoices: Sequence[Mapping[str, Any]], today: str) -> dict[str, Any]:
  """buildGronTeknikFile: {xml (None when no invoice passed), file_name, arenden (one per invoice and installation type),
  blockers, warnings, requested_total}. `utforare` is the company's 12-digit identity."""
  arenden: list[dict[str, Any]] = []
  xml: list[str] = []
  blockers: list[dict[str, Any]] = []
  warnings: list[str] = []
  file_year: str | None = None

  for invoice in invoices:

    def block(code: str, message: str, invoice: Mapping[str, Any] = invoice) -> None:
      blockers.append({"invoice_id": invoice["id"], "invoice_number": invoice.get("invoice_number"), "code": code, "message": message})

    result = evaluate_gron_teknik_claim(invoice, today)
    if not result["ok"]:
      blockers.append(result["blocker"])
      continue
    claim = result["value"]
    # The claim read the buyer already; the file needs the whole number.
    buyer = read_claim_buyer(invoice)
    if not buyer["ok"]:
      block(buyer["code"], buyer["message"])
      continue

    year = claim["betalnings_datum"][:4]
    if file_year and year != file_year:
      block(
        "MIXED_PAYMENT_YEARS",
        f"Fakturan betalades {year}, men filen innehåller redan betalningar från {file_year}. Skatteverket kräver en separat fil per betalningsår.",
      )
      continue
    if len(arenden) + len(claim["installations"]) > GRON_TEKNIK_MAX_ARENDEN_PER_FILE:
      block(
        "TOO_MANY_CASES",
        f"Skatteverket tillåter högst {GRON_TEKNIK_MAX_ARENDEN_PER_FILE} ärenden per fil, och varje typ av installation är ett eget ärende. Skapa ytterligare en fil för resten.",
      )
      continue
    file_year = year

    label = claim["invoice_number"] if claim["invoice_number"] is not None else claim["invoice_id"]
    warnings.extend(f"Faktura {label}: {warning}" for warning in claim["warnings"])

    faktura_nr = file_faktura_nr(invoice.get("invoice_number"))
    for index, installation in enumerate(claim["installations"]):
      arenden.append(
        {
          "invoice_id": claim["invoice_id"],
          "invoice_number": claim["invoice_number"],
          "personnummer_last4": claim["personnummer_last4"],
          "betalnings_datum": claim["betalnings_datum"],
          "work_type": installation["work_type"],
          "kostnad": installation["kostnad"],
          "betalt_belopp": installation["betalt_belopp"],
          "begart_belopp": installation["begart_belopp"],
        }
      )
      # The invoice's övrig kostnad (travel, machinery) is stated once, on its first ärende, so the ärenden add up to it.
      xml.extend(_arende_xml(claim, installation, faktura_nr=faktura_nr, kopare=buyer["value"], ovrig_kostnad=claim["ovrig_kostnad"] if index == 0 else 0))

  file_name = f"gron_teknik_begaran_{today}.xml"
  if not arenden:
    return {"xml": None, "file_name": file_name, "arenden": arenden, "blockers": blockers, "warnings": warnings, "requested_total": 0}

  lines = [
    '<?xml version="1.0" encoding="UTF-8"?>',
    f'<Begaran xmlns="{NAMESPACE}">',
    f"\t<NamnPaBegaran>{escape_xml(js_slice(name, 16))}</NamnPaBegaran>",
    "\t<TypAvBegaran>GRON_TEKNIK</TypAvBegaran>",
    f"\t<Utforare>{utforare}</Utforare>",
    *xml,
    "</Begaran>",
  ]
  requested_total = 0.0
  for arende in arenden:
    requested_total += arende["begart_belopp"]
  return {"xml": "\n".join(lines), "file_name": file_name, "arenden": arenden, "blockers": blockers, "warnings": warnings, "requested_total": requested_total}
