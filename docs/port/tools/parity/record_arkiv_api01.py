"""Record the arkiv.api.01 fixtures from Accounted (PLAN §6.2), on seeded cases.

docs/port/tools/parity/setup.sh                          # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_arkiv_api01.py     # writes tests/parity/arkiv/*.expected.json.gz"""

import json
import os
import random
import subprocess
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/arkiv"

TODAYS = ["2026-09-15", "2026-02-28", "2027-12-31", "2028-02-29"]
DAYS = ["2024-01-31", "2025-08-31", "2026-01-01", "2026-07-17", "2026-09-30", "2026-11-15", "2027-02-28", "2027-08-29", "2029-12-31"]
NAMES = ["Fastighets AB Kvarnen", "Almi", " Kapital  Invest AB ", "", "Åre Ö&Ä"]
ORG_NUMBERS = ["5560167452", "556016-7452"]
AMOUNTS = [0, 0.05, 299, 1234.57, 10416.67, 12500, 333333.33, 1000000]
MONTHS = [0, 1, 3, 9, 12, 24, 36, 60]
PERIODS = ["monthly", "quarterly", "yearly", "one_time", "weekly"]
YES_NO = ["yes", "no"]
NOTICE = ["3 månader före bindningstidens slut", "90 dagar", "45 dagar", "6 MÅNADERS uppsägning", "2 months", "100 days", "Ingen uppsägning", "12"]
RHYTHM = ["månadsvis", "kvartalsvis", "Quarterly", "per år", "per year", "Annually", "årligen", "1 year"]
TERMS = [
  "10% per year, compounded",
  "Räntan läggs till KAPITALET",
  "payable at maturity",
  "Ränta vid förfall",
  "11,1 % per år, betalas månadsvis",
  "upon conversion",
  "due on the Maturity Date",
]
CURRENCIES = ["SEK", "EUR"]


def party(prefix: str) -> dict[str, list[Any]]:
  return {f"{prefix}_name": NAMES, f"{prefix}_org_number": ORG_NUMBERS}


SCHEMAS: dict[str, dict[str, list[Any]]] = {
  "agreement.rental": {
    **party("landlord"),
    "monthly_rent": AMOUNTS,
    "rent_currency": CURRENCIES,
    "starts_on": DAYS,
    "ends_on": DAYS,
    "notice_months": MONTHS,
    "renewal_terms": ["3 år i taget"],
    "premises_address": ["Vasagatan 12"],
    "deposit_amount": AMOUNTS,
  },
  "agreement.lease": {
    **party("lessor"),
    "monthly_fee": AMOUNTS,
    "currency": CURRENCIES,
    "starts_on": DAYS,
    "term_months": MONTHS,
    "ends_on": DAYS,
    "object_description": ["Volvo XC40"],
    "first_payment": AMOUNTS,
    "residual_value": AMOUNTS,
  },
  "agreement.loan": {
    **party("lender"),
    "principal": AMOUNTS,
    "currency": CURRENCIES,
    "interest_rate": [0, 3.45, 6, 7.95, 11.1],
    "disbursed_on": DAYS,
    "term_months": MONTHS,
    "maturity_on": DAYS,
    "amortisation_free_months": MONTHS,
    "instalment_frequency": RHYTHM,
    "instalment_amount": AMOUNTS,
    "interest_terms": TERMS,
    "loan_number": ["500050956"],
  },
  "agreement.subscription": {
    **party("provider"),
    "fee_amount": AMOUNTS,
    "currency": CURRENCIES,
    "fee_period": PERIODS,
    "starts_on": DAYS,
    "ends_on": DAYS,
    "auto_renewal": YES_NO,
    "notice_period": NOTICE,
    "service_description": ["Fortnox Bokföring"],
  },
  "agreement.insurance": {
    **party("insurer"),
    "premium_amount": AMOUNTS,
    "currency": CURRENCIES,
    "premium_period": PERIODS,
    "starts_on": DAYS,
    "ends_on": DAYS,
    "notice_months": MONTHS,
    "auto_renewal": YES_NO,
    "policy_number": ["P-1"],
    "cover_description": ["Egendom"],
  },
  "agreement.employment": {
    "employee_name": NAMES,
    "monthly_salary": AMOUNTS,
    "currency": CURRENCIES,
    "starts_on": DAYS,
    "ends_on": DAYS,
    "notice_months": MONTHS,
    "employment_form": ["probation", "permanent"],
    "role_title": ["Snickare"],
  },
  "agreement.shareholder": {
    **party("adhering_party"),
    "effective_on": DAYS,
    "signed_on": DAYS,
    "ends_on": DAYS,
    "company_name": NAMES,
    "adherence": YES_NO,
    "parties_summary": ["A och B"],
  },
  "agreement.investment": {
    **party("investor"),
    "investment_amount": AMOUNTS,
    "currency": CURRENCIES,
    "closing_on": DAYS,
    "signed_on": DAYS,
    "adherence": YES_NO,
  },
  "agreement.customer": {
    **party("customer"),
    "fee_amount": AMOUNTS,
    "currency": CURRENCIES,
    "fee_period": PERIODS,
    "starts_on": DAYS,
    "ends_on": DAYS,
    "notice_months": MONTHS,
    "service_description": ["Bokföring"],
  },
  "agreement.other": {
    **party("counterparty"),
    "amount": AMOUNTS,
    "currency": CURRENCIES,
    "starts_on": DAYS,
    "signed_on": DAYS,
    "ends_on": DAYS,
    "notice_months": MONTHS,
    "subject": ["Core-programmet"],
  },
}


def derive_case(rng: random.Random, schema: str) -> list[Any]:
  payload: dict[str, Any] = {}
  for name, values in SCHEMAS[schema].items():
    if rng.random() < 0.15:
      continue
    value = rng.choice(values)
    normalized = None if rng.random() < 0.08 else value
    payload[name] = {
      "value": rng.choice([value, None]) if normalized is None else value,
      "normalized": normalized,
      "page": rng.choice([None, 1, 2, 3]),
      "quote": None,
    }
  review = [name for name in payload if rng.random() < 0.06]
  return [schema, payload, review, rng.choice(TODAYS)]


def pages_case(rng: random.Random) -> list[Any]:
  words = ["uppsägningstid tre månader ", "Hyran är 12 500 kr ", "lorem ipsum ", "Räntan läggs till ", "🏠 lokal ", "x"]
  pages = [[rng.choice(words), rng.choice([1, 200, 900, 2500])] for _ in range(rng.randint(1, 9))]
  question = rng.choice(["Vad är uppsägningstiden?", "Hur hög är hyran?", "När höjs RÄNTAN på lånet?", "Vad?", "lokalens adress 12 500"])
  wanted = rng.sample(range(1, 12), rng.randint(0, 4)) if rng.random() < 0.4 else None
  return [pages, question, wanted]


PAGE = "Räntesats fn 2025-11-27: Intervall 1 - 60 11,10 %. Kredittid: | 60 månader\n**Förfallodagar** för betalning av ränta: den sista varje månad."
QUOTES = [
  "Kredittid: 60 månader",
  "KREDITTID 60 MÅNADER",
  "Intervall 1 - 60 11,10 % ... Kredittid: 60 månader [...] den sista varje månad",
  "Intervall 1 - 60 11,10 % … Kredittid: 72 månader",
  "60 ... 11,10",
  "...",
  "",
  "Förfallodagar för betalning ... nej",
  "sista varje",
  "hyra 5000",
]
# The most relevant page nearly fills the budget; the opening page still rides along inside a tenth more.
OPENING = [[["lorem ipsum ", 900], ["uppsägningstid tre månader ", 2000]], "Vad är uppsägningstiden?", None]


TITLE_DATES = [*DAYS, " 2026-05-22 ", "igår", "2026-5-2", 20260522, ""]
TITLE_FIELDS: dict[str, dict[str, list[Any]]] = {
  "receipt": {"merchant_name": NAMES, "receipt_date": TITLE_DATES},
  "supplier_invoice": {"supplier_name": NAMES, "invoice_number": ["215066768", 4990, 1.5, " "], "invoice_date": TITLE_DATES, "due_date": DAYS},
  "credit_note": {"supplier_name": NAMES, "credit_date": TITLE_DATES},
  "customer_invoice": {"customer_name": NAMES, "invoice_number": ["F-1001", 1001], "invoice_date": TITLE_DATES},
  "bank_statement": {"bank_name": NAMES, "period_end": TITLE_DATES},
  "tax_account_statement": {"period_end": TITLE_DATES},
  "registration.bolagsverket": {"company_name": NAMES, "issued_on": TITLE_DATES, "registration_date": TITLE_DATES},
  "filing.bolagsverket": {
    "filing_type": ["ändringsanmälan (ny styrelseledamot)", "Anmälan till BOLAGSVERKET: ny", "nyemission; registrering", "(utan namn)", "årsredovisning. 2025"],
    "filed_on": TITLE_DATES,
  },
  "decision.skatteverket": {"decision_type": ["registerutdrag", "ändrad preliminärskatt", "Omprövning"], "decision_date": TITLE_DATES},
  "minutes.board": {"meeting_date": TITLE_DATES},
  "minutes.agm": {"meeting_kind": ["extra", "ordinary", " extra "], "meeting_date": TITLE_DATES},
  "share_subscription_list": {"decision_date": TITLE_DATES},
  "annual_report": {"fiscal_year_end": TITLE_DATES, "signed_on": TITLE_DATES},
  **{
    schema: {
      name: values if name.endswith("_name") else TITLE_DATES
      for name, values in {**fields, "document_date": DAYS, "disbursed_on": DAYS}.items()
      if name.endswith(("_name", "_on", "_date"))
    }
    for schema, fields in SCHEMAS.items()
  },
  "generic": {"counterparty_name": NAMES, "document_date": TITLE_DATES},
}
FILE_NAMES = ["IMG_7485.jpg", "Avtal.final.PDF", "utan ändelse", "a.x", "arkiv.tar.gz", "bild.jpegxl", "scan.p\u017ff", ".pdf", "rad.pdf\n"]


def title_case(rng: random.Random, doc_type: str | None) -> list[Any]:
  payload: dict[str, Any] = {}
  for name, values in TITLE_FIELDS.get(doc_type or "generic", {}).items():
    if rng.random() < 0.15:
      continue
    value = rng.choice(values)
    payload[name] = {"value": value, "normalized": rng.choice([value, value, value, None])}
  return [doc_type, rng.choice(FILE_NAMES), rng.choice([payload] * 9 + [None]), rng.choice([None] * 9 + ["Lån 500050956"])]


def underlag_case(rng: random.Random) -> list[Any]:
  extracted: dict[str, Any] = {}
  if rng.random() < 0.9:
    extracted["supplier"] = rng.choice([None, {}, *({"name": name} for name in [*NAMES, " Systembolaget ", None])])
  if rng.random() < 0.9:
    fields = {"invoiceNumber": ["4990", "", None], "invoiceDate": ["2026-09-11", "igår", "", None], "currency": [*CURRENCIES, None]}
    extracted["invoice"] = rng.choice([None, *([{name: rng.choice(values) for name, values in fields.items()}] * 5)])
  if rng.random() < 0.9:
    extracted["totals"] = rng.choice([None, {}, *({"total": total} for total in [*AMOUNTS, None, "2388.80"])])
  return [extracted, rng.choice([None, "receipt", "supplier_invoice", "credit_note", "customer_invoice", "minutes.agm", "agreement.loan"])]


def record(tmp: Path, export: str, name: str, cases: Iterable[list[Any]]) -> None:
  inputs = tmp / f"{export}.input.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  command = ["node", str(HERE / "run.mjs"), "parity:arkiv_api01_oracle.ts", export, str(inputs), "--out", str(OUT / f"{name}.expected.json.gz")]
  subprocess.run([*command, "--conditions", "react-server"], check=True, env={**os.environ, "TZ": "UTC"})


def main() -> None:
  rng = random.Random(20261231)
  weights = {"agreement.loan": 200}
  derived = [derive_case(rng, schema) for schema in SCHEMAS for _ in range(weights.get(schema, 80))]
  with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    record(tmp, "derive", "derive_agreement", [*derived, ["minutes.board", {}, [], TODAYS[0]]])
    record(tmp, "askPages", "ask_pages", [*(pages_case(rng) for _ in range(120)), OPENING])
    record(tmp, "quoteOnPage", "ask_quote", [[PAGE, quote] for quote in QUOTES])
    record(tmp, "title", "document_title", [title_case(rng, doc_type) for doc_type in [None, *TITLE_FIELDS] for _ in range(25)])
    record(tmp, "underlag", "underlag_payload", [*(underlag_case(rng) for _ in range(120)), [None, "receipt"], [[], None]])


if __name__ == "__main__":
  main()
