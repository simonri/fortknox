"""Re-record the invoice editor parity fixtures from Accounted (PLAN §6.2), invoicing.api.05.

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_invoicing_editor.py      # writes the editor_*.expected.json.gz files

| Fixture (under invoicing/)                       | TS                                                                 | Python                                                           |
| ------------------------------------------------ | ------------------------------------------------------------------ | ---------------------------------------------------------------- |
| editor_draft_send_lines.expected.json.gz          | src/lib/invoices/editor/voucher-preview.ts#proposeDraftSendLines    | api.invoices.editor_voucher_preview.propose_draft_send_lines      |
| editor_credit_note_send_lines.expected.json.gz    | src/lib/invoices/editor/voucher-preview.ts#proposeCreditNoteSendLines | api.invoices.editor_voucher_preview.propose_credit_note_send_lines |
| editor_payment_summary.expected.json.gz           | invoicing_editor_oracle.ts#paymentSummary                           | api.invoices.editor_payment_summary (build, describe, reason, terms) |

The draft grid crosses the form's awkward rows (cleared and absent numbers, text rows, sub-öre quantities, prices and
discounts, absent per-row rates that fall back to the customer's), every VAT treatment, momsregistrerad or not,
ROT / RUT / grön teknik rows and foreign currencies; the credit grid SEK and foreign originals with and without
their SEK twins, unnumbered and imported originals, deductions and dimension bags; the payment summary every payee
shape (bankgiro valid or not, plusgiro, bank account, Swish, IBAN, BIC-only, routing), the show flags, the QR modes
of company and invoice, customers at home and abroad, stored per-currency accounts, a chosen payee and payment links.
The inputs are seeded, so a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/invoicing"
SEED = 20261124
UNDEFINED = {"$undefined": True}

TREATMENTS = ["standard_25", "reduced_12", "reduced_6", "reverse_charge", "export", "exempt"]
RATES = [25, 12, 6, 0]
QUANTITIES = [1, 2, 3, 0.5, 2.5, 0.333, 1.25, 7.125, 10, 0.01, 0.1, 0.7, 0, "3", "", None, UNDEFINED, {"$num": "NaN"}]
PRICES = [99.99, 1234.565, 0.01, 0.05, 33.33, 1.005, 2.675, 12500, 450, 0.1, 19.99, 999.995, 0.2, 0.3, None, UNDEFINED, "100"]
DISCOUNTS = [None, UNDEFINED, 0, 10, 12.5, 33.333, 50, 100, 7.5]
ENTITY_TYPES = ["aktiebolag", "enskild_firma"]
WORK_TYPES = {"rot": ["bygg", "el", "vvs"], "rut": ["stadning", "tradgard"], "gron_teknik": ["solceller", "lagring"]}


def pick(rng: random.Random, values: list[object]) -> object:
  return rng.choice(values)


def draft_item(rng: random.Random) -> dict[str, object]:
  if rng.random() < 0.12:
    return {"line_type": "text"}
  item: dict[str, object] = {}
  if rng.random() < 0.7:
    item["line_type"] = "product"
  item["quantity"] = pick(rng, QUANTITIES) if rng.random() < 0.6 else rng.randint(1, 50_000) / 1000
  item["unit_price"] = pick(rng, PRICES) if rng.random() < 0.6 else rng.randint(1, 10**7) / 100
  discount = pick(rng, DISCOUNTS)
  if discount is not UNDEFINED:
    item["discount_percent"] = discount
  if rng.random() < 0.8:
    item["vat_rate"] = pick(rng, [*RATES, None])
  if rng.random() < 0.15:
    kind = rng.choice(["rot", "rut", "gron_teknik"])
    item["deduction_type"] = kind
    item["work_type"] = rng.choice([*WORK_TYPES[kind], None])
  return item


def draft_case(rng: random.Random) -> list[object]:
  data: dict[str, object] = {
    "invoiceNumber": rng.choice(["1043", "F-2026001", None]),
    "currency": "SEK" if rng.random() < 0.9 else rng.choice(["EUR", "USD"]),
    "vatTreatment": rng.choice(TREATMENTS),
    "vatRegistered": rng.random() < 0.85,
    "defaultVatRate": rng.choice(RATES),
    "items": [draft_item(rng) for _ in range(rng.choice([0, 1, 1, 2, 3, 5]))],
    "entityType": rng.choice(ENTITY_TYPES),
  }
  if rng.random() < 0.2:
    data["defaultDimensions"] = rng.choice([{"1": "100"}, {}, None])
  return [data]


def credit_item(rng: random.Random, i: int) -> dict[str, object]:
  quantity = rng.choice([1, 2, 0.5, 3.25, 10])
  unit_price = rng.choice([1000, 99.99, 450, 1.005, 12500, 33.33])
  rate = rng.choice(RATES)
  line_total = round(quantity * unit_price, 2)
  item: dict[str, object] = {
    "id": f"item-{i}",
    "invoice_id": "original-1",
    "sort_order": i,
    "line_type": "text" if rng.random() < 0.08 else "product",
    "description": rng.choice(["Konsulttid", "Material", ""]),
    "quantity": quantity,
    "unit": "st",
    "unit_price": unit_price,
    "line_total": line_total,
    "vat_rate": rate,
    "vat_amount": round(line_total * rate / 100, 2),
  }
  if rng.random() < 0.2:
    item["discount_percent"] = rng.choice([10, 12.5, 50])
  if rng.random() < 0.1:
    kind = rng.choice(["rot", "rut"])
    item["deduction_type"] = kind
    item["work_type"] = rng.choice(WORK_TYPES[kind])
  if rng.random() < 0.1:
    item["dimensions"] = {"1": "100", "6": "P1"}
  if rng.random() < 0.1:
    item["revenue_account"] = rng.choice(["3001", "3041"])
  return item


def credit_case(rng: random.Random) -> list[object]:
  items = [credit_item(rng, i) for i in range(rng.choice([1, 1, 2, 3]))]
  priced = [it for it in items if it["line_type"] != "text"]
  subtotal = round(sum(float(it["line_total"]) for it in priced), 2)  # type: ignore[arg-type]
  vat_amount = round(sum(float(it["vat_amount"]) for it in priced), 2)  # type: ignore[arg-type]
  total = round(subtotal + vat_amount, 2)
  currency, rate = rng.choice([("SEK", None), ("SEK", None), ("EUR", 11.4567), ("USD", 10.25)])
  original: dict[str, object] = {
    "id": "original-1",
    "customer_id": "customer-1",
    "invoice_number": rng.choice(["1043", "F-2026001", "1043", None]),
    "external_invoice_number": rng.choice([None, "EXT-77"]),
    "status": "sent",
    "currency": currency,
    "exchange_rate": rate,
    "exchange_rate_date": "2026-07-01" if rate else None,
    "subtotal": subtotal,
    "vat_amount": vat_amount,
    "total": total,
    "subtotal_sek": None,
    "vat_amount_sek": None,
    "total_sek": None,
    "vat_treatment": rng.choice(TREATMENTS),
    "vat_rate": 25,
    "delivery_country": rng.choice([None, None, "DE", "US"]),
    "deduction_total": rng.choice([0, 0, 0, 1500]),
    "default_dimensions": rng.choice([None, {}, {"1": "100"}]),
    "items": items,
  }
  if rate is not None and rng.random() < 0.6:
    original["subtotal_sek"] = round(subtotal * rate, 2)
    original["vat_amount_sek"] = round(vat_amount * rate, 2)
    original["total_sek"] = round(total * rate, 2)
  if rate is not None and rng.random() < 0.2:
    original["exchange_rate"] = None
  return [original, {"entityType": rng.choice(ENTITY_TYPES), "today": "2026-10-05"}]


def account(rng: random.Random) -> dict[str, object]:
  return {
    "bank_name": rng.choice(["Andra banken", None, "SEB"]),
    "clearing_number": rng.choice([None, "6123"]),
    "account_number": rng.choice([None, "456789012"]),
    "bankgiro": rng.choice([None, "5050-1055", "1234-5678"]),
    "plusgiro": rng.choice([None, "4711-3"]),
    "swish": rng.choice([None, "1234567890"]),
    "iban": rng.choice([None, "SE4550000000058398257466", "DE89370400440532013000"]),
    "bic": rng.choice([None, "ESSESESS"]),
    "bank_code": rng.choice([None, "021000021"]),
    "foreign_account_number": rng.choice([None, "123456789"]),
  }


def settings(rng: random.Random) -> dict[str, object]:
  s: dict[str, object] = {
    "company_name": "Exempelbolaget AB",
    "org_number": rng.choice(["5566778899", "199001011234", None, ""]),
    "bank_name": rng.choice(["Exempelbanken", None, "  "]),
    "clearing_number": rng.choice([None, None, "6123"]),
    "account_number": rng.choice([None, None, "456789012"]),
    "bankgiro": rng.choice(["5050-1055", "5050-1055", None, "1234-5678", "50501055"]),
    "plusgiro": rng.choice([None, None, "4711-3", "12345"]),
    "swish": rng.choice(["1234567890", None, "123", "070-123 45 67"]),
    "iban": rng.choice([None, None, "SE4550000000058398257466"]),
    "bic": rng.choice([None, None, "ESSESESS"]),
    "invoice_show_swish": rng.choice([True, False, None]),
    "invoice_show_bankgiro": rng.choice([True, True, False, None]),
    "invoice_show_plusgiro": rng.choice([True, False, None]),
    "invoice_show_bank_account": rng.choice([True, False, None]),
    "invoice_show_iban": rng.choice([True, False, None]),
    "invoice_show_ocr": rng.choice([True, False, None]),
    "invoice_qr_mode": rng.choice(["auto", "bank_app", "swish", "payment_link", "none", None]),
    "ore_rounding": rng.choice([True, False, None]),
    "invoice_credit_terms_text": rng.choice([None, "Betalning inom 30 dagar.\nAndra raden.", "  ", "Netto 10"]),
    "invoice_late_fee_text": rng.choice([None, "Dröjsmålsränta enligt räntelagen.", " "]),
    "invoice_credit_terms_text_en": rng.choice([None, "Payment within 30 days.\nSecond line.", " "]),
    "invoice_late_fee_text_en": rng.choice([None, "Interest on late payment.", ""]),
  }
  if rng.random() < 0.35:
    s["invoice_payment_accounts"] = {rng.choice(["EUR", "USD", "SEK"]): account(rng)}
  return s


def summary_case(rng: random.Random) -> list[object]:
  data: dict[str, object] = {
    "settings": settings(rng),
    "currency": rng.choice(["SEK", "SEK", "SEK", "EUR", "USD"]),
    "payee": account(rng) if rng.random() < 0.15 else None,
    "customer": rng.choice(
      [
        {"customer_type": "swedish_business"},
        {"customer_type": "swedish_business"},
        {"customer_type": "individual"},
        {"customer_type": "individual"},
        {"customer_type": "eu_business", "country": "DK"},
        {"customer_type": "swedish_business", "country": "SE"},
        {"customer_type": "non_eu_business", "country": "US"},
        None,
      ]
    ),
    "lang": rng.choice(["sv", "en"]),
    "autoPaymentLink": rng.random() < 0.2,
    "invoice": {
      "invoice_number": rng.choice(["1043", "F-2026001", None, "ABC"]),
      "document_type": rng.choices(["invoice", "proforma", "quote", "delivery_note"], weights=[12, 1, 1, 1])[0],
      "total": rng.choice([12500, 12500, 99.5, 1250.75, 3062.5, 0, -500, 0.4]),
      "deduction_total": rng.choice([0, 0, 0, 2500, 12500]),
      "ore_rounding": rng.choice([True, False]),
      "qr_mode": rng.choice([None, None, "auto", "bank_app", "swish", "payment_link", "none"]),
      "payment_link_url": rng.choice([None, None, "https://pay.example.com/abc", "  ", ""]),
      "due_date": rng.choice(["2026-11-01", None]),
      "invoice_date": rng.choice(["2026-10-02", None]),
    },
  }
  return [data]


def record(name: str, module: str, export: str, cases: list[list[object]]) -> None:
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / f"{name}.cases.json"
    inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
    out = OUT / f"{name}.expected.json.gz"
    subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(out), "--conditions", "react-server"], check=True)


def main() -> None:
  rng = random.Random(SEED)
  OUT.mkdir(exist_ok=True)
  record("editor_draft_send_lines", "src/lib/invoices/editor/voucher-preview.ts", "proposeDraftSendLines", [draft_case(rng) for _ in range(1500)])
  record(
    "editor_credit_note_send_lines", "src/lib/invoices/editor/voucher-preview.ts", "proposeCreditNoteSendLines", [credit_case(rng) for _ in range(800)]
  )
  record("editor_payment_summary", "parity:invoicing_editor_oracle.ts", "paymentSummary", [summary_case(rng) for _ in range(1500)])


if __name__ == "__main__":
  main()
