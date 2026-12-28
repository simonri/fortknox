"""Re-record the invoicing.api.27 parity fixtures from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                              # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_invoicing_api27.py  # writes the fixtures below

Fixtures (under invoicing/):
  reminder_decision.expected.json.gz
    TS:     lib/reminders/policy.ts decideReminder
    Python: api.invoices.reminders_policy.decide_reminder
  reminder_email.expected.json.gz
    TS:     lib/reminders/templates.ts renderReminderEmail
    Python: api.invoices.reminders_templates.render_reminder_email

Seeded cases: every stop of the policy with one fact off at a time, ladders of random levels and dates around their gaps, and
mails over every level, language, company text, payment account, part payment, deduction, payment link and footer.
"""

import json
import random
import subprocess
import tempfile
from datetime import date, timedelta
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/invoicing"
SEED = 20261227

INVOICE = {
  "kind": "invoice",
  "status": "sent",
  "invoiceDate": "2026-11-02",
  "dueDate": "2026-12-02",
  "remaining": 1250,
  "credited": False,
  "delivery": "delivered",
  "imported": False,
  "autogiro": False,
  "recipient": "kund@example.se",
  "customerExcluded": False,
  "withCollections": False,
}
FACTS: dict[str, list[Any]] = {
  "kind": ["other"],
  "status": ["overdue", "partially_paid", "paid", "draft", "cancelled", "credited"],
  "remaining": [0, -1, 0.01],
  "credited": [True],
  "delivery": ["not_delivered", "no_history"],
  "imported": [True],
  "autogiro": [True],
  "recipient": [None],
  "customerExcluded": [True],
  "withCollections": [True],
}


def history(rng: random.Random, due: date) -> list[dict[str, Any]]:
  rows = []
  for level in range(1, rng.choice([1, 1, 2, 3, 4])):
    status = rng.choice(["sent"] * 8 + ["reserved", "failed", "failed"])
    row: dict[str, Any] = {
      "level": level,
      "status": status,
      "sentOn": (due + timedelta(days=rng.randint(1, 70))).isoformat() if status == "sent" and rng.random() < 0.95 else None,
      "providerStatus": rng.choice([None, "delivered", "delivered", "delivered", "delayed", "bounced", "complained", "failed", "suppressed"]),
      "responseType": rng.choice([None] * 12 + ["marked_paid", "disputed"]),
      "legacy": rng.random() < 0.05,
    }
    if status == "failed":
      row |= rng.choice([{}, {"outcomeUnknown": True}, {"outcomeUnknown": False}, {"outcomeUnknown": False}])
    rows.append(row)
  rng.shuffle(rows)
  return rows


def decision(rng: random.Random) -> dict[str, Any]:
  due = date(2026, 10, 1) + timedelta(days=rng.randint(0, 90))
  facts = {**INVOICE, "dueDate": due.isoformat(), "invoiceDate": (due - timedelta(days=rng.choice([10, 30]))).isoformat()}
  if rng.random() < 0.4:
    key = rng.choice(list(FACTS))
    facts[key] = rng.choice(FACTS[key])
  return {
    "today": (due + timedelta(days=rng.randint(-2, 110))).isoformat(),
    "schedule": {"days": rng.choice([[15, 30, 45], [7, 21, 35], [1, 2, 365]])},
    "enabledAt": rng.choice([None, "2026-09-01T09:00:00Z", "2026-09-01T09:00:00Z", "2026-10-31T23:30:00Z", "2026-10-15T22:30:00+00:00"]),
    "invoice": facts,
    "history": history(rng, due),
    "picked": rng.random() < 0.3,
  }


TEXTS: list[Any] = [
  None,
  {},
  {"level_1": {"subject": "Påminnelse {fakturanummer}", "body": "Hej <b>{kundnamn}</b>, {dagar} dagar sedan.\r\nHälsningar {Företag}"}},
  {"level_2": {"subject": "Rad ett\nRad två { förnamn }", "body": "   "}, "level_3": {"body": "Betala {belopp} & {okänd} nu."}},
  {"level_1": None, "level_2": {"subject": 7}, "level_3": {"subject": "", "body": "{fakturadatum} {förfallodatum} {betala_senast}"}},
]


def mail(rng: random.Random) -> dict[str, Any]:
  amount = rng.choice([2500, 12500, 0.1, 999.995, 1234567.89])
  company = {
    "company_name": rng.choice(["Säljaren AB", "  Å & Ö <i>AB</i> ", None]),
    "entity_type": rng.choice(["aktiebolag", "enskild_firma"]),
    "org_number": rng.choice(["5566778899", "199001011234", None]),
    "registered_office": rng.choice(["Stockholm", "Malmö <b>", "", None]),
    "vat_number": rng.choice(["SE556677889901", None]),
    "f_skatt": rng.random() < 0.5,
    "bankgiro": rng.choice(["123-4567", None]),
    "plusgiro": rng.choice(["12 34 56-7", None]),
    "swish": rng.choice(["1231234567", None]),
    "iban": rng.choice(["SE3550000000054910000003", None]),
    "bic": rng.choice(["ESSESESS", None]),
    "bank_name": rng.choice(["SEB", None]),
    "clearing_number": rng.choice(["5000", None]),
    "account_number": rng.choice(["54910000003", None]),
    "invoice_show_ocr": rng.choice([True, False, None]),
    "invoice_primary_color": rng.choice(["#1a2B3c", "red", "#12345", None]),
    "ore_rounding": rng.choice([True, False, None]),
    "reminder_text_overrides": rng.choice(TEXTS),
  }
  invoice = {
    "invoice_number": rng.choice(["F-1042", "1042", "", None]),
    "invoice_date": "2026-11-02",
    "due_date": "2026-12-02",
    "status": "sent",
    "document_type": "invoice",
    "total": rng.choice([12500, 12500.4]),
    "currency": rng.choice(["SEK", "SEK", "EUR", "usd"]),
    "deduction_total": rng.choice([None, 0, 5000]),
    "credited_invoice_id": None,
    "payment_details": None,
    "payment_link_url": rng.choice([None, "", " https://pay.example.se/l/abc?a=1&b=2 "]),
    "autogiro_payer_number": rng.choice([None, None, None, "1234567"]),
  }
  customer = {
    "name": rng.choice(["Kund AB", " Erik Öst ", "<script>x</script>", "{belopp}"]),
    "contact_person": rng.choice([None, "Anna Berg", "Berg, Anna"]),
    "customer_type": rng.choice(["individual", "swedish_business"]),
    "language": rng.choice(["sv", "en", None]),
  }
  return {
    "level": rng.choice([1, 2, 3]),
    "invoice": invoice,
    "customer": customer,
    "company": company,
    "amount": amount,
    "remaining": rng.choice([amount, amount, round(amount / 3, 2)]),
    "payBy": "2027-01-24",
    "overdueDays": rng.randint(1, 400),
    "actionUrl": rng.choice(["https://app.fortknox.example/invoice-action/tok123?a=1&b=2", None]),
    "replyTo": rng.choice(["faktura@saljaren.se", None, ""]),
  }


def record(tmp: str, name: str, export: str, cases: list[list[Any]]) -> None:
  inputs = Path(tmp) / f"{name}.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  module, function = export.split("#")
  subprocess.run(["node", str(RUN), module, function, str(inputs), "--out", str(OUT / f"{name}.expected.json.gz")], check=True)


def main() -> None:
  rng = random.Random(SEED)
  with tempfile.TemporaryDirectory() as tmp:
    record(tmp, "reminder_decision", "src/lib/reminders/policy.ts#decideReminder", [[decision(rng)] for _ in range(2500)])
    record(tmp, "reminder_email", "src/lib/reminders/templates.ts#renderReminderEmail", [[mail(rng)] for _ in range(600)])


if __name__ == "__main__":
  main()
