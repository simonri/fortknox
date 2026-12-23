"""Re-record the booking-template and booking-mode parity fixtures from Accounted (PLAN §6.2, the mapping engine).

  docs/port/tools/parity/setup.sh                                            # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_bookkeeping_booking_templates.py    # writes the *.expected.json.gz files

Covers src/lib/bookkeeping/booking-templates.ts through bookkeeping_booking_templates_oracle.ts (the catalogue, the
lookup, searchTemplates, the curated lists, validateTemplateForEntity, findMatchingTemplates and
buildMappingResultFromTemplate) plus stripBankNoise directly, and src/lib/bookkeeping/booking-mode.ts. The inputs are
derived from the catalogue itself (every keyword, MCC and account, both signs, every form) and from fixed edge
strings and amounts, so a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import gzip
import json
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
BOOKKEEPING = HERE.parents[3] / "services/api/src/api/tests/parity/bookkeeping"
ORACLE = "parity:bookkeeping_booking_templates_oracle.ts"
TEMPLATES = "src/lib/bookkeeping/booking-templates.ts"
BOOKING_MODE = "src/lib/bookkeeping/booking-mode.ts"

UNDEFINED = {"$undefined": True}
FORMS = ["enskild_firma", "aktiebolag", "ideell_forening", "ekonomisk_forening", "bostadsrattsforening"]
FORM_ARGS = [UNDEFINED, *FORMS]
DIRECTIONS = [UNDEFINED, "expense", "income", "transfer"]

NOISE_TEXTS = [
  "",
  " ",
  "milersättning april överföring via internet",
  "elräkning autogiro",
  "vattenfall bg-betalning",
  "kund x bgmax",
  "swish till anna överföring",
  "kortköp ica supermarket",
  "lokalhyra mars 2026",
  "internet bet 1",
  "internet bet 1 if skadeförsäkring",
  "överföring via internetbetalning",
  "autogirobetalning telia",
  "  insättning  \t lön \n",
  "swish från kalle",
  "pg betalningpg-betalning",
  "webbköp amazon﻿",
  " kortbetalning　ikea ",
  "bankgiroplusgiro",
  "överföring mellan konton sparkonto",
]

EXTRA_DESCRIPTIONS = [
  "Gas station",
  "Google Ads campaign",
  "XYZ123ABC",
  "Löneutbetalning",
  "Bensin okq8",
  "software subscription cloud hosting domain",
  "Google cloud hosting",
  "milersättning april",
  "milersättning april Överföring via internet",
  "körersättning Q1",
  "Bahnhof bredband mars",
  "traktamente Stockholm april",
  "utlandstraktamente Tyskland",
  "BYGGMAX LJUSDAL",
  "TULLVERKET IMPORTAVGIFT",
  "FORDONSSKATT TRANSPORTSTYRELSEN",
  "HERTZ BILUTHYRNING ARLANDA",
  "HERTZ",
  "UPWORK ESCROW",
  "Insättning aktiekapital",
  "TILLVÄXTVERKET PROJEKTBIDRAG",
  "NORDIC WELLNESS GBG",
  "IDROTTSMASSAGE STHLM",
  "ICA MAXI STOCKHOLM",
  "Vercel Aug",
  "HOTEL HANSSON K3667",
  "Vattenfall el 2026-08",
  "Fjärrvärme Göteborg Energi",
  "SPOTIFY",
  "el-räkning",
  "EL",
  "el:vattenfall",
  "ab hyra/el",
  "Ström & el",
  "e.l",
  "Julklapp till kund restaurang",
  "Presentkort restaurang lunch",
  "present kund middag",
  "presentation lunch",
  "representationsgåva",
  "representationsmiddag",
  "Uber Eats",
  "UBER TRIP",
  "HUBER GMBH",
  "Bolt Food",
  "Stripe Tax calculation fee",
  "Stripe: Billing - Usage Fee",
  "Stripe-betalning Tax AB",
  "Skatteverket skattekonto",
  "Wise fee skatt",
  "GITHUB COPILOT",
  "Microsoft 365 Copilot",
  "GOOGLE*ADS1234",
  "GOOGLE *WORKSPACE",
  "Telia molnväxel",
  "Telia fast telefoni",
  "=uber",
  "Överföring via internet",
  "INTERNET BET 1",
  "",
]

AMOUNTS = [-1250, 1250, -1120, 1120, -0.01, 0.01, -999.99, 12500, -1000.005, 1060, -212, 0]


def catalogue() -> list[dict]:
  path = Path(tempfile.mkdtemp()) / "templates.json"
  args = Path(tempfile.mkdtemp()) / "one.json"
  args.write_text(json.dumps({"cases": [{"args": []}]}))
  subprocess.run(["node", str(RUN), ORACLE, "templates", str(args), "--out", str(path)], check=True)
  return json.loads(path.read_text())["cases"][0]["result"]


def account_tokens(templates: list[dict]) -> list[str]:
  accounts = sorted({t[f] for t in templates for f in ("debit_account", "credit_account", "debit_account_ab", "credit_account_ab") if f in t})
  prefixes = sorted({a[:n] for a in accounts for n in (1, 2, 3, 4)})
  return [*prefixes, "1930", "501x", "0", "19300", "١٩٣٠", "5010\n"]


def search_cases(templates: list[dict]) -> list[list[object]]:
  words = sorted({w for t in templates for kw in t["keywords"] for w in kw.split()})
  names = sorted({t["name_sv"] for t in templates} | {t["name_en"] for t in templates})
  queries = [
    *words,
    *names,
    *account_tokens(templates),
    "",
    "   ",
    "lokalhyra",
    "software",
    "spotify",
    "pension",
    "annonsering EU",
    "ANNONSERING  eu",
    "premises_",
    "rent office",
    "moms 25",
  ]
  return [[q, form] for q in queries for form in FORM_ARGS]


def tx(description: object, amount: object, merchant: object = None, mcc: object = None, **extra: object) -> dict[str, object]:
  return {"description": description, "merchant_name": merchant, "amount": amount, "mcc_code": mcc, **extra}


def match_cases(templates: list[dict]) -> list[list[object]]:
  keywords = sorted({kw for t in templates for kw in t["keywords"]})
  mccs = sorted({m for t in templates for m in t["mcc_codes"]})
  txs: list[dict[str, object]] = []
  for kw in keywords:
    txs += [tx(kw, -100), tx(kw.upper(), 100), tx(None, -250, kw)]
  for mcc in [*mccs, 9999]:
    txs += [tx("XYZ", -100, None, mcc), tx("XYZ", 100, None, mcc)]
  for text in NOISE_TEXTS + EXTRA_DESCRIPTIONS:
    txs += [tx(text, -1230.97), tx(text, 500), tx(text, 0, "Bahnhof")]
  # More than ten matching templates in each direction, so the top-10 cut and the order of equal confidences show.
  for direction, amount in (("expense", -100), ("income", 100)):
    long_keywords = [
      next(kw for kw in t["keywords"] if len(kw) > 3) for t in templates if t["direction"] == direction and any(len(kw) > 3 for kw in t["keywords"])
    ]
    txs += [tx(" ".join(long_keywords), amount), tx(" ".join(reversed(long_keywords)), amount, "", 5541)]
  txs += [
    tx("Gas station", -500, "OKQ8", 5541),
    tx("HERTZ", -2400, None, 7512),
    tx("Google cloud hosting", -999, None, 4816),
    tx("software subscription cloud hosting domain", -100, None, 5817),
    tx("Bensin okq8", 1000, None, 5541),
    tx("ICA MAXI STOCKHOLM", -299, "ICA Maxi"),
    tx("spotify", -109, "", 0),
  ]
  cases: list[list[object]] = []
  for i, t in enumerate(txs):
    forms = FORM_ARGS if i % 7 == 0 or i >= len(txs) - 60 else [UNDEFINED, FORMS[i % len(FORMS)]]
    cases += [[t, form] for form in forms]
  return cases


def mapping_cases(templates: list[dict]) -> list[list[object]]:
  cases: list[list[object]] = []
  for t in templates:
    for form in FORMS:
      for amount in AMOUNTS:
        for registered in [UNDEFINED, True, False, None] if amount in (-1250, 1250) else [UNDEFINED, False]:
          cases.append([t["id"], {}, tx("Underlag", amount, "M"), form, registered])
  fx = [
    {"amount": -125, "currency": "USD", "amount_sek": -1250, "exchange_rate": 10},
    {"amount": -100, "currency": "EUR", "amount_sek": None, "exchange_rate": 11.5},
    {"amount": -100, "currency": "USD", "amount_sek": -1000, "exchange_rate": 10},
    {"amount": 100, "currency": "USD", "amount_sek": 1000, "exchange_rate": 10},
    {"amount": -33.33, "currency": "EUR", "amount_sek": None, "exchange_rate": 11.4567},
    {"amount": -50, "currency": "EUR", "amount_sek": None, "exchange_rate": None},
    {"amount": -50, "currency": "SEK", "amount_sek": -999, "exchange_rate": 2},
    {"amount": -50, "currency": None, "amount_sek": None, "exchange_rate": None},
  ]
  for template_id in ("it_saas_subscription", "it_saas_eu", "revenue_standard_25", "travel_hotel", "revenue_reduced_12", "it_cloud_hosting"):
    for f in fx:
      cases.append([template_id, {}, {"description": "FX", **f}, "aktiebolag", UNDEFINED])
  overrides = [
    {"reverse_charge_supplier_type": "non_eu_business"},
    {"reverse_charge_supplier_type": "swedish_business"},
    {"debit_account": "4535"},
    {"debit_account": "4415"},
    {"debit_account": "4599"},
    {"default_private": True},
    {"deductibility": "non_deductible"},
    {"vat_treatment": "reduced_6"},
    {"vat_treatment": "export"},
    {"vat_treatment": None},
  ]
  for o in overrides:
    for amount in (-1000, 1000):
      cases.append(["it_cloud_hosting", o, tx("Override", amount), "enskild_firma", UNDEFINED])
  # The company's skattekonto account: a template's 1630 books on it, every other account stays.
  for template_id in [t["id"] for t in templates if "1630" in (t["debit_account"], t["credit_account"], t.get("debit_account_ab"), t.get("credit_account_ab"))]:
    for form, account in (("enskild_firma", "2012"), ("enskild_firma", "1630"), ("aktiebolag", "1630")):
      for amount in (-1000, 1000):
        cases.append([template_id, {}, tx("Skattekonto", amount), form, UNDEFINED, account])
  for overrides_1630 in ({"debit_account": "1630"}, {"credit_account": "1630"}, {"debit_account_ab": "1630"}):
    for form in ("enskild_firma", "aktiebolag"):
      cases.append(["vehicle_fuel", overrides_1630, tx("Skattekonto", -1000), form, UNDEFINED, "2012"])
  cases.append(["vehicle_fuel", {}, {"amount": -800}, "enskild_firma", UNDEFINED])  # description undefined
  cases.append(["vehicle_fuel", {}, {"amount": -800, "description": None}, "enskild_firma", UNDEFINED])
  return cases


def booking_mode_cases() -> dict[str, list[list[object]]]:
  settings = [
    None,
    UNDEFINED,
    {},
    {"accounting_method": "accrual"},
    {"accounting_method": "cash"},
    {"accounting_method": ""},
    {"accounting_method": None},
    {"accounting_method": "accrual", "defer_invoice_booking": True},
    {"accounting_method": "accrual", "defer_invoice_booking": False},
    {"accounting_method": "accrual", "defer_invoice_booking": None},
    {"accounting_method": "cash", "defer_invoice_booking": True},
    {"accounting_method": "other", "defer_invoice_booking": False},
    {"defer_invoice_booking": True},
  ]
  amounts = [0, 0.004, 0.005, 0.0049999, -0.005, -0.006, 0.01, 500, None, UNDEFINED, 1e-9, -1e-9]
  partial = [
    [{"invoiceAlreadyBooked": booked, "accountingMethod": method, "priorPaidAmount": prior, "paysRemainingInFull": full}]
    for booked in (False, True)
    for method in ("cash", "accrual", "")
    for prior in amounts
    for full in (True, False)
  ]
  customer: list[list[object]] = []
  supplier: list[list[object]] = []
  for method in ("accrual", "cash", "", "other"):
    customer.append([method, None])
    supplier.append([method, None])
    customer.append([method, UNDEFINED])
    for amount in amounts:
      base = {"journal_entry_id": None, "status": "sent", "paid_at": None, "paid_amount": amount}
      customer.append([method, base])
      supplier.append(
        [method, {"registration_journal_entry_id": None, "payment_journal_entry_id": None, "status": "registered", "paid_at": None, "paid_amount": amount}]
      )
    for key, value in (
      ("journal_entry_id", "je-1"),
      ("journal_entry_id", ""),
      ("status", "paid"),
      ("status", "partially_paid"),
      ("paid_at", "2026-03-12"),
      ("paid_at", ""),
    ):
      customer.append([method, {"status": "sent", key: value}])
    for key, value in (
      ("registration_journal_entry_id", "je-1"),
      ("payment_journal_entry_id", "je-2"),
      ("payment_journal_entry_id", ""),
      ("status", "paid"),
      ("paid_at", "2026-03-12"),
    ):
      supplier.append([method, {"status": "registered", key: value}])
  return {
    "booksInvoicesOnIssue": [[s] for s in settings],
    "invoiceBookingMoment": [[s] for s in settings],
    "cashPartialBlockReason": partial,
    "creditNoteNeedsJournalEntry": customer,
    "supplierCreditNoteNeedsJournalEntry": supplier,
  }


def record(module: str, export: str, cases: list[list[object]], out: Path, tmp: Path) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}, ensure_ascii=False))
  subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(out)], check=True)


def main() -> None:
  templates = catalogue()
  out = BOOKKEEPING
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    record(ORACLE, "templates", [[]], out / "booking_templates_catalogue.expected.json.gz", t)
    record(ORACLE, "byId", [[x["id"]] for x in templates] + [["nonexistent"], [""]], out / "booking_templates_by_id.expected.json.gz", t)
    record(ORACLE, "search", search_cases(templates), out / "booking_templates_search.expected.json.gz", t)
    curated = [[form, d] for form in FORM_ARGS for d in DIRECTIONS]
    record(ORACLE, "common", curated, out / "booking_templates_common.expected.json.gz", t)
    record(ORACLE, "advanced", curated, out / "booking_templates_advanced.expected.json.gz", t)
    record(ORACLE, "validate", [[x["id"], form] for x in templates for form in FORMS], out / "booking_templates_validate.expected.json.gz", t)
    record(ORACLE, "match", match_cases(templates), out / "booking_templates_match.expected.json.gz", t)
    record(ORACLE, "mapping", mapping_cases(templates), out / "booking_templates_mapping.expected.json.gz", t)
    record(TEMPLATES, "stripBankNoise", [[s.lower()] for s in NOISE_TEXTS + EXTRA_DESCRIPTIONS], out / "booking_templates_strip_bank_noise.expected.json.gz", t)
    for export, cases in booking_mode_cases().items():
      name = "".join("_" + c.lower() if c.isupper() else c for c in export)
      record(BOOKING_MODE, export, cases, out / f"booking_mode_{name}.expected.json.gz", t)


if __name__ == "__main__":
  sys.exit(main())
