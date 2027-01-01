"""Record the intents' fixtures from Accounted (agent.api.05, PLAN §6.2), on seeded cases.

docs/port/tools/parity/setup.sh                          # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_agent_api05.py     # writes tests/parity/agent/intent_*.expected.json.gz and kept_sections"""

import json
import random
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/agent"

INTENTS = [
  "general.help",
  "transaction.categorization",
  "inbox.bulk-book",
  "invoice.draft",
  "supplier_invoice.review",
  "vat.review",
  "bokslut.step",
  "verifikation.draft",
  "kpi.explain",
  "settings.help",
  "onboarding.empty",
]
AMOUNTS = [None, 0, 0.5, 99.8, 1200, 13800.255, 1234567.89, 1.0005, 0.0004]
SIGNED = [*AMOUNTS, -184, -12345.678]
CURRENCIES = [None, "SEK", "EUR", "USD"]
LOOSE_CURRENCIES = [*CURRENCIES, "", " eur ", "sek"]
RATES = [None, 0, 11.5, 10.9455, 1]
NAMES = [None, "", "Clas Ohlson", "Nordvind Molntjänst BV"]
DATES = [None, "2026-05-12"]
STATUSES = [None, "open", "locked", "closed", "unknown"]
CHATS: list[Any] = [
  None,
  None,
  {"channel": "whatsapp", "user_note": "# lunch\nmed kund"},
  {"channel": "whatsapp", "caption": "kvitto"},
  {"channel": "whatsapp", "representation": {"participants": [{"name": "Anna Berg", "company": "Volvo"}], "purpose": None, "event_date": None}},
  {"channel": "whatsapp", "representation": {"participants": [], "purpose": None, "event_date": None, "denied": True}},
  {"channel": "whatsapp", "pending_question": {"type": "context", "asked_at": "2026-05-12T13:00:00Z", "status": "moved_to_app"}},
]


def transaction(rng: random.Random) -> dict[str, Any]:
  def underlag() -> dict[str, Any]:
    candidate = rng.random() < 0.3
    return {
      "kind": rng.choice(["receipt", "invoice_inbox"]),
      "document_id": rng.choice([None, "doc-1"]),
      "merchant_name": rng.choice(NAMES),
      "receipt_date": rng.choice(DATES),
      "total_amount": rng.choice(AMOUNTS),
      "vat_amount": rng.choice(AMOUNTS),
      "currency": rng.choice(CURRENCIES),
      "is_restaurant": rng.choice([None, False, True]),
      "is_systembolaget": rng.choice([None, False, True]),
      "raw_extraction": None,
      "chat_answers": rng.choice(CHATS),
      "match": "candidate" if candidate else "linked",
      **(
        {"confidence": rng.choice([0.5, 0.845, 0.995, 1]), "match_reasons": rng.choice([[], ["Belopp", "Datum"]]), "inbox_item_id": rng.choice([None, "item-1"])}
        if candidate
        else {}
      ),
    }

  tx = {
    "id": "tx-1",
    "date": rng.choice(DATES),
    "description": rng.choice([None, "", "ESPRESSO HOUSE"]),
    "amount": rng.choice(SIGNED),
    "currency": rng.choice(CURRENCIES),
    "counterparty_name": None,
  }
  return {"transaction": tx if rng.random() < 0.95 else None, "underlag": [underlag() for _ in range(rng.randrange(4))]}


def inbox(rng: random.Random) -> dict[str, Any]:
  items = [
    {
      "item_id": f"item-{n}",
      "status": rng.choice(["bookable", "bookable", "not_matched", "already_booked"]),
      "merchant_name": rng.choice(NAMES),
      "invoice_date": rng.choice(DATES),
      "total": rng.choice(AMOUNTS),
      "vat_amount": rng.choice(AMOUNTS),
      "currency": rng.choice(CURRENCIES),
      "tx_date": rng.choice(DATES),
      "tx_amount": rng.choice(AMOUNTS),
      "tx_currency": rng.choice(CURRENCIES),
      "tx_amount_sek": rng.choice(AMOUNTS),
      "tx_description": rng.choice([None, "KORTKÖP"]),
    }
    for n in range(rng.randrange(5))
  ]
  return {"items": items, "bookable_count": 0}


def invoice(rng: random.Random) -> dict[str, Any]:
  customer = {
    "id": "c",
    "name": rng.choice(NAMES),
    "customer_type": rng.choice([None, "eu_business"]),
    "country": rng.choice([None, "SE", "NL"]),
    "vat_number": rng.choice([None, "NL123456789B01"]),
    "vat_number_validated": rng.choice([None, False, True]),
    "org_number": rng.choice([None, "5560360793"]),
  }
  settings = {
    "moms_period": rng.choice([None, "quarterly"]),
    "vat_registered": rng.choice([None, False, True]),
    "accounting_method": rng.choice([None, "cash"]),
    "invoice_default_days": rng.choice([None, 0, 30]),
  }
  recent = [
    {
      "invoice_number": rng.choice([None, "F-1"]),
      "invoice_date": rng.choice(DATES),
      "status": rng.choice([None, "paid"]),
      "total": rng.choice(AMOUNTS),
      "currency": rng.choice(CURRENCIES),
    }
    for _ in range(rng.randrange(3))
  ]
  return {"customer": rng.choice([None, customer, customer]), "recent_invoices": recent, "invoice": None, "company_invoice_context": rng.choice([None, settings, settings])}


def extraction(rng: random.Random) -> dict[str, Any]:
  found = {
    "supplier": {"name": rng.choice(NAMES), "orgNumber": rng.choice([None, "5560360793"]), "vatNumber": rng.choice([None, "NL1"])},
    "invoice": {"currency": rng.choice(LOOSE_CURRENCIES)},
    "totals": {"total": rng.choice(AMOUNTS), "vatAmount": rng.choice(AMOUNTS)},
    "vatBreakdown": [{"rate": rng.choice([6, 12.5, 25]), "base": 1, "amount": rng.choice(AMOUNTS[1:])} for _ in range(rng.randrange(3))],
  }
  return {key: value for key, value in found.items() if rng.random() < 0.85}


def supplier_invoice(rng: random.Random) -> dict[str, Any]:
  row = {
    "id": "i",
    "arrival_number": rng.choice([None, 7]),
    "supplier_invoice_number": rng.choice([None, "F-42"]),
    "invoice_date": rng.choice(DATES),
    "due_date": rng.choice(DATES),
    "status": rng.choice([None, "registered"]),
    "currency": rng.choice(LOOSE_CURRENCIES),
    "subtotal": 1,
    "vat_amount": rng.choice(SIGNED),
    "total": rng.choice(SIGNED),
    "vat_amount_sek": rng.choice([None, 2760]),
    "total_sek": rng.choice([None, None, 13800]),
    "exchange_rate": rng.choice(RATES),
    "vat_treatment": rng.choice([None, "standard_25"]),
    "reverse_charge": rng.choice([None, False, True]),
    "payment_reference": rng.choice([None, "123"]),
    "is_credit_note": rng.choice([None, False, True]),
    "document_id": rng.choice([None, "doc-1"]),
  }
  supplier = {"id": "s", "name": rng.choice(NAMES), "org_number": rng.choice([None, "5560360793"]), "vat_number": rng.choice([None, "NL1"]), "country": rng.choice([None, "SE", "NL"])}
  return {
    "invoice": row if rng.random() < 0.97 else None,
    "supplier": rng.choice([None, supplier, supplier]),
    "items": [
      {
        "description": rng.choice([None, "Molnlagring"]),
        "quantity": 1,
        "unit_price": 1,
        "line_total": rng.choice(SIGNED),
        "vat_rate": rng.choice([None, 0, 12.5, 25]),
        "account_number": rng.choice([None, "6540"]),
      }
      for _ in range(rng.choice([0, 1, 2, 22]))
    ],
    "recent_invoices_from_supplier": [
      {
        "invoice_number": rng.choice([None, "F-31"]),
        "invoice_date": rng.choice(DATES),
        "total": rng.choice(SIGNED),
        "total_sek": rng.choice([None, 12650]),
        "currency": rng.choice(LOOSE_CURRENCIES),
        "exchange_rate": rng.choice(RATES),
        "status": rng.choice([None, "paid"]),
      }
      for _ in range(rng.randrange(3))
    ],
    "inbox_extraction": rng.choice([None, extraction(rng)]),
    "document_extraction": rng.choice([None, extraction(rng)]),
  }


def vat(rng: random.Random) -> dict[str, Any]:
  period = {"period_type": rng.choice([None, "monthly"]), "year": 2026, "period": 5, "label": rng.choice([None, "2026-05"])}
  return {"period": period, "company_moms_period": rng.choice([None, "monthly"]), "filing_deadline": None}


def bokslut(rng: random.Random) -> dict[str, Any]:
  period = {
    "id": "p",
    "period_start": rng.choice([None, "2025-01-01"]),
    "period_end": rng.choice([None, "2025-12-31"]),
    "status": rng.choice(["open", "locked", "closed"]),
    "lock_date": rng.choice([None, "2026-02-01T10:00:00+00:00"]),
  }
  return {
    "step_id": rng.choice([None, "accruals"]),
    "period_lookup_failed": rng.choice([False, True]),
    "fiscal_period": rng.choice([None, period, period]),
    "entity_type": rng.choice([None, "aktiebolag"]),
  }


def verifikation(rng: random.Random) -> dict[str, Any]:
  entry = {"id": "e", "entry_date": rng.choice(DATES), "description": rng.choice([None, "Inköp"]), "status": rng.choice([None, "draft", "posted"])}
  return {
    "entry": rng.choice([None, entry, entry]),
    "current_lines": [
      {
        "account_number": rng.choice([None, "5410"]),
        "debit_amount": rng.choice([None, 0, 500, 99.8, 1234567.89]),
        "credit_amount": rng.choice([None, 0, 500, 99.8]),
        "description": rng.choice([None, "Bank"]),
      }
      for _ in range(rng.randrange(4))
    ],
    "period_status": rng.choice(
      [None, {"period_id": rng.choice([None, "p"]), "status": rng.choice(STATUSES), "lock_date": rng.choice([None, "2026-06-30"])}]
    ),
    "description_hint": rng.choice([None, "", "Köp av router"]),
    "underlag": [
      {
        "document_id": rng.choice([None, "doc-1"]),
        "file_name": rng.choice([None, "kvitto.pdf"]),
        "merchant_name": rng.choice(NAMES),
        "receipt_date": rng.choice(DATES),
        "total_amount": rng.choice(AMOUNTS),
        "vat_amount": rng.choice(AMOUNTS),
        "currency": rng.choice(CURRENCIES),
        "raw_extraction": None,
      }
      for _ in range(rng.randrange(3))
    ],
  }


def kpi(rng: random.Random) -> dict[str, Any]:
  return {"kpi_key": "översikt", "value": rng.choice(SIGNED), "period_label": rng.choice([None, "maj"]), "trend": rng.choice([None, "upp"])}


CAPTURED: dict[str, tuple[int, Callable[[random.Random], dict[str, Any]]]] = {
  "general.help": (6, lambda rng: {"route": rng.choice([None, "", "/transactions"])}),
  "transaction.categorization": (200, transaction),
  "inbox.bulk-book": (150, inbox),
  "invoice.draft": (100, invoice),
  "supplier_invoice.review": (300, supplier_invoice),
  "vat.review": (10, vat),
  "bokslut.step": (40, bokslut),
  "verifikation.draft": (200, verifikation),
  "kpi.explain": (30, kpi),
  "settings.help": (6, lambda rng: {"panel": rng.choice([None, "tax"])}),
  "onboarding.empty": (12, lambda rng: {"route": rng.choice([None, "/customers"]), "subject": rng.choice([None, "kunder"])}),
}
ROUTES = [None, "", "/", "/transactions", "/customers/1", "/invoices", "/supplier-invoices", "/bookkeeping", "/assets", "/reports", "/salary", "/kpi"]


def captures() -> list[list[Any]]:
  periods = [
    {"period_type": kind, "year": 2026, "period": number} for kind in ("monthly", "quarterly", "yearly") for number in (1, 4, 11)
  ]
  return [
    *(["onboarding.empty", {"route": route}, None] for route in ROUTES),
    ["onboarding.empty", {"route": "/kpi", "subject": "nyckeltal"}, None],
    ["onboarding.empty", {}, None],
    ["general.help", {}, None],
    ["general.help", {"route": "/kpi"}, None],
    ["settings.help", {"panel": "tax"}, None],
    ["settings.help", {}, None],
    ["kpi.explain", {"kpi_key": "marginal", "value": 12.5, "trend": "upp"}, None],
    *(["vat.review", args, settings] for args in periods for settings in (None, {"moms_period": "monthly"})),
    *(["vat.review", {"year": 2026, "period": 3}, {"moms_period": kind}] for kind in (None, "monthly", "quarterly", "yearly")),
  ]


def sections(rng: random.Random) -> list[Any]:
  numbers = ["5560125790", "5560125790", "556012-5790", "5566778899", None, "2002010112360001", "2002010112360002"]
  keys = ["board", "statuses", "payrolls", "financialReports", "financialReportsComplete"]
  values: list[Any] = [None, [], {}, "", 0, [{"a": 1}], True]

  def snapshot() -> dict[str, Any]:
    found = {"orgNumber": rng.choice(numbers), **{key: rng.choice(values) for key in keys if rng.random() < 0.8}}
    missing = rng.choice([None, "board", rng.sample(keys, rng.randrange(6)), ["board", 5]])
    return found if missing is None else {**found, "incompleteSections": missing}

  return [snapshot(), rng.choice([None, snapshot(), snapshot(), snapshot()])]


def record(name: str, export: str, cases: list[list[Any]]) -> None:
  with tempfile.TemporaryDirectory() as directory:
    fixture = Path(directory) / "cases.json"
    fixture.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
    command = ["node", HERE / "run.mjs", "parity:agent_intents_oracle.ts", export, fixture, "--conditions", "react-server", "--out", OUT / f"{name}.expected.json.gz"]
    subprocess.run(command, check=True)


if __name__ == "__main__":
  seeded = random.Random(20270105)
  record("intent_shapes", "shape", [[intent_id] for intent_id in INTENTS])
  record(
    "intent_prompts",
    "prompt",
    [[intent_id, build(seeded), seeded.choice([None, "", "Konsultbolag.\nEn ägare."])] for intent_id, (count, build) in CAPTURED.items() for _ in range(count)],
  )
  record("intent_captures", "capture", captures())
  record("kept_sections", "kept", [sections(seeded) for _ in range(500)])
