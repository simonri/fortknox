"""Re-record documents.api.05's parity fixtures from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                               # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_documents_api05.py   # writes the *.expected.json.gz files

| Fixture (documents/)        | TS                                               | Python (api.documents.)                          |
| --------------------------- | ------------------------------------------------ | ------------------------------------------------ |
| link_holder_reason_sv       | link-holder.ts#documentHeldElsewhereReasonSv     | link_holder.document_held_elsewhere_reason_sv    |
| link_holder_reason_en       | link-holder.ts#documentHeldElsewhereReasonEn     | link_holder.document_held_elsewhere_reason_en    |
| reading_prepaid_deduction   | reading/assemble.ts#prepaidDeduction             | reading.assemble.prepaid_deduction               |
| reading_vat_country         | reading/assemble.ts#countryFromVatIdentifier     | reading.assemble.country_from_vat_identifier     |
| reading_project_extraction  | reading/assemble.ts#projectExtraction            | reading.assemble.project_extraction              |
| reading_same_value          | reading/assemble.ts#sameValue                    | reading.assemble.same_value                      |
| reading_resolve             | reading/resolve.ts#resolveDocumentReading        | reading.resolve.resolve_document_reading         |

Pinned by services/api/src/api/tests/parity/documents/test_parity_link_holder.py and test_parity_reading.py. The
holders are a fixed grid (no holder, every status the refusal names and some it does not, numbered and draft
verifikat, series casing); the readings are seeded (SEED), so a re-record against the same Accounted commit reproduces
the files byte for byte. No Peppol input is recorded (the reader is a function), and a Swedish VAT number only ever
stands beside a Swedish address or none: vat's swedishVatNumberAbroad is still a stub in the port.
"""

import copy
import json
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/documents"
SEED = 20261213

STATUSES = ["posted", "reversed", "draft", "cancelled", None]
VOUCHERS = [("A", 12), ("b", 3), ("", 7), (None, 1), ("A", None), ("A", 0), (None, None)]


def holders() -> list[object]:
  grid: list[object] = [None]
  for status in STATUSES:
    for series, number in VOUCHERS:
      grid.append({"journal_entry_id": "je-holder", "status": status, "voucher_series": series, "voucher_number": number})
  return grid


def record(export: str, name: str) -> None:
  cases = [{"args": [holder]} for holder in holders()]
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": cases}, f)
  subprocess.run(["node", str(RUN), "src/lib/documents/link-holder.ts", export, f.name, "--out", str(OUT / f"{name}.expected.json.gz")], check=True)


def record_cases(module: str, export: str, name: str, cases: list[list[object]]) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": [{"args": args} for args in cases]}, f)
  subprocess.run(["node", str(RUN), module, export, f.name, "--out", str(OUT / f"{name}.expected.json.gz")], check=True)


UNDEFINED = {"$undefined": True}
ABSENT = object()

AMOUNTS: list[object] = [0, 1, -1, 7.75, -7.75, 7.755, 148, -500, 1250, 0.005, 1e-9, 100.004, 9, 2.75, 48, "12", None, True]
VATS: list[object] = [
  None,
  "",
  "  ",
  "SE556677889901",
  "SE 5566 7788 9901",
  "SESL000D",
  "SE5566778899",
  "EL094014201",
  "XI123456789",
  "GB123456789",
  "DE123456789",
  "de 123 456 789",
  "NO123456789MVA",
  "US12-3456789",
  "FR12345678901",
  "S",
  5566,
]
ORGS: list[object] = [None, "", "5566778899", "556677-8899", "165566778899", "550000-0003", "5500000001", "SE556677889901", "abc"]
NAMES: list[object] = [None, "", "  Kafé Exempel  ", "KAFÉ EXEMPEL", "Exempel Leverantör AB", "Exempel  Leverantör   AB", "Ågren & Öst", 42]
DATES: list[object] = [None, "", "2026-10-02", "2 oktober 2026", "02.10.2026", "20261002", "2026-13-40", " 2026-10-03 "]
GIROS: list[object] = [None, "", "123-4567", "1234567", " 1234 567 ", "12345-6789"]
IBANS: list[object] = [None, "SE45 5000 0000 0583 9825 7466", "DE89370400440532013000"]
CURRENCIES: list[object] = [None, "", "sek", "SEK", "eur", " usd ", 1]
KINDS: list[object] = [None, "receipt", "supplier_invoice", "credit_note", "government_letter", "other", "invoice", ""]
SWEDISH_ADDRESSES: list[object] = [None, "", "Storgatan 1, 111 22 Stockholm", "Provgatan 1, 11122 Exempelstad"]
FOREIGN_ADDRESSES: list[object] = [None, "1 Example Road\nSingapore 123456\nSingapore", "Hauptstr. 1, 10117 Berlin, DE", "Storgatan 1, 111 22 Stockholm"]


def _maybe(rng: random.Random, values: list[object], absent: float = 0.15) -> object:
  return ABSENT if rng.random() < absent else rng.choice(values)


def _put(out: dict[str, object], key: str, value: object) -> None:
  if value is not ABSENT:
    out[key] = value


def extraction(rng: random.Random) -> dict[str, object]:
  supplier: dict[str, object] = {}
  vat = _maybe(rng, VATS)
  _put(supplier, "name", _maybe(rng, NAMES))
  _put(supplier, "orgNumber", _maybe(rng, ORGS))
  _put(supplier, "vatNumber", vat)
  swedish = isinstance(vat, str) and vat.replace(" ", "").upper().startswith("SE")
  _put(supplier, "address", _maybe(rng, SWEDISH_ADDRESSES if swedish else FOREIGN_ADDRESSES))
  for key in ("bankgiro", "plusgiro", "bic"):
    _put(supplier, key, _maybe(rng, GIROS))
  _put(supplier, "iban", _maybe(rng, IBANS))
  invoice: dict[str, object] = {}
  _put(invoice, "invoiceNumber", _maybe(rng, [None, "", "K-42", "INV-1001", " CN-9 "]))
  _put(invoice, "invoiceDate", _maybe(rng, DATES))
  _put(invoice, "dueDate", _maybe(rng, DATES))
  _put(invoice, "paymentReference", _maybe(rng, [None, "1234567897", "1234 5678 97", ""]))
  _put(invoice, "currency", _maybe(rng, CURRENCIES))
  _put(invoice, "creditedInvoiceNumber", _maybe(rng, [None, "INV-0900", ""]))
  totals: dict[str, object] = {}
  _put(totals, "total", _maybe(rng, AMOUNTS))
  _put(totals, "prepaidAmount", _maybe(rng, AMOUNTS, 0.5))
  _put(totals, "roundingAmount", _maybe(rng, [None, 0, 0.14, -0.4, "0.1"], 0.4))
  raw: dict[str, object] = {}
  _put(raw, "supplier", supplier if rng.random() > 0.05 else rng.choice([None, "x", []]))
  _put(raw, "invoice", invoice)
  _put(raw, "totals", totals)
  _put(raw, "documentKind", _maybe(rng, KINDS))
  rows = rng.choice([0, 1, 2, 3])
  if rows or rng.random() < 0.3:
    raw["vatBreakdown"] = [
      {"rate": rng.choice([25, 12, 6, 0, "25", None]), "base": rng.choice([100, 40.18, 94.68, -400, 1000]), "amount": rng.choice([25, 4.82, 8.32, -100, 250])}
      for _ in range(rows)
    ]
  if rng.random() < 0.5:
    raw["lineItems"] = [
      {
        "description": rng.choice(["Kaffe", "  Konsult  timme ", None, 5]),
        "quantity": rng.choice([1, 2, None, 0.5]),
        "unitPrice": rng.choice([45, None, -400]),
        "lineTotal": rng.choice([45, -400, None, "45"]),
        "vatRate": rng.choice([12, 25, None]),
      }
      for _ in range(rng.choice([0, 1, 2]))
    ]
  if rng.random() < 0.2:
    raw["totalSource"] = "prominent"
  if rng.random() < 0.15:
    raw["confidence"] = rng.choice([0.95, 1, 0, 0.9])
  return raw


def corrected(rng: random.Random, base: dict[str, object]) -> dict[str, object]:
  """A person's edit of `base`: some fields changed or cleared, sometimes marked in personFields."""
  out = copy.deepcopy(base)
  supplier = out.get("supplier")
  invoice = out.get("invoice")
  if isinstance(supplier, dict) and rng.random() < 0.5:
    supplier["name"] = rng.choice(["Kafé Exempel Södermalm", None, "KAFE EXEMPEL"])
  if isinstance(invoice, dict) and rng.random() < 0.5:
    invoice["invoiceDate"] = rng.choice(["2026-10-03", None])
  if isinstance(invoice, dict) and rng.random() < 0.3:
    invoice["invoiceNumber"] = None
  if rng.random() < 0.3:
    out["documentKind"] = rng.choice(KINDS[1:])
  if rng.random() < 0.3:
    out["personFields"] = rng.sample(["supplier.name", "invoice.invoiceDate", "totals.total", "invoice.invoiceNumber", "bogus"], 2)
  return out


ARKIV_PAYLOADS: list[tuple[str, dict[str, object]]] = [
  (
    "receipt",
    {
      "merchant_name": {"value": "KAFÉ EXEMPEL", "normalized": "KAFÉ EXEMPEL", "page": 1, "quote": "KAFÉ EXEMPEL"},
      "receipt_date": {"normalized": "2026-10-02", "page": 1, "quote": "2 okt 2026"},
      "total_amount": {"normalized": 148, "page": 2, "quote": " 148 kr "},
      "merchant_org_number": {"value": "550000-0003", "page": 0},
    },
  ),
  (
    "credit_note",
    {
      "total_amount": {"value": "500,00 kr", "normalized": 500, "page": 1, "quote": "Att få tillbaka"},
      "invoice_reference": {"normalized": "INV-0900", "page": 1.5, "quote": ""},
      "supplier_name": {"value": "Exempel Leverantör AB"},
    },
  ),
  (
    "supplier_invoice",
    {
      "invoice_number": {"normalized": "INV-1001", "page": 1},
      "bankgiro": {"normalized": "1234567", "page": 1},
      "ocr_reference": {"normalized": "1234567897"},
      "due_date": {"value": "31.10.2026"},
      "currency": {"normalized": "sek"},
    },
  ),
  ("generic", {"counterparty_name": "not a field", "document_date": {"normalized": "2026-10-02"}}),
]

READ_AT = "2026-10-02T10:00:00.000Z"
DOC_ID = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"


def reading_inputs(rng: random.Random) -> dict[str, object]:
  model = extraction(rng)
  person = corrected(rng, model) if rng.random() < 0.5 else copy.deepcopy(model)
  kept = rng.random() < 0.4
  document = None
  if rng.random() < 0.85:
    document = {
      "id": DOC_ID,
      "mime_type": rng.choice(["image/jpeg", "application/pdf", "text/html", "text/plain", "application/xhtml+xml", None]),
      "file_name": rng.choice(["kvitto.jpg", "psd2-response_1.json", None]),
      "upload_source": rng.choice(["file_upload", "email", "e_invoice", "whatsapp", "api", "mail_hunt", None]),
      "doc_type": rng.choice([None, "receipt", "supplier_invoice", "credit_note", "agreement.loan"]),
      "extracted_data": person if kept else rng.choice([model, None]),
      "extraction_model": rng.choice(["claude-sonnet-4-6", "skipped:ai_unconfigured", "failed:timeout", None, ""]),
      "extracted_at": READ_AT,
      "model_reading": {"extracted_data": model, "extraction_model": "claude-sonnet-4-6", "extracted_at": rng.choice([READ_AT, "2026-09-01T00:00:00.000Z"])}
      if kept
      else None,
    }
  item = None
  if rng.random() < 0.8:
    context = rng.choice(
      [
        None,
        {"channel": "peppol", "peppol_sender_endpoint": "0007:5500000001", "peppol_provider": "qvalia"},
        {"peppol_sender_endpoint": "0088:7300000000001"},
        {"mail_from": "kvitto@example.test", "mail_received_at": "2026-10-01T08:00:00+00:00"},
        {"intake_source": "mcp"},
      ]
    )
    item = {
      "id": "11111111-1111-4111-8111-111111111111",
      "document_id": rng.choice([DOC_ID, None]),
      "source": rng.choice(["upload", "email", "peppol", "whatsapp", "mail_hunt", None]),
      "extracted_data": rng.choice([person, person, None, "not a record"]),
      "extraction_skipped": rng.choice([False, True, None]),
      "kind_hint": rng.choice([None, None, "receipt", "supplier_invoice", "credit_note", "bogus"]),
      "channel_context": context,
      "email_from": rng.choice([None, "faktura@example.test"]),
      "email_received_at": rng.choice([None, "2026-10-01T07:00:00+00:00"]),
      "matched_supplier_id": rng.choice([None, "s-1"]),
    }
  arkiv = None
  if rng.random() < 0.5:
    schema_type, payload = rng.choice(ARKIV_PAYLOADS)
    arkiv = {"schema_type": schema_type, "payload": payload}
  supplier = None
  if rng.random() < 0.4:
    supplier = {
      "name": rng.choice(["Kafé Exempel", "Exempel Leverantör AB", None, ""]),
      "org_number": rng.choice(["550000-0003", "5500000001", None]),
      "vat_number": rng.choice(["SE550000000101", None]),
      "bankgiro": rng.choice(["1234567", None]),
      "plusgiro": None,
      "iban": rng.choice(["SE4550000000058398257466", None]),
    }
  return {"item": item, "document": document, "peppol": None, "arkiv": arkiv, "supplier": supplier}


def record_reading() -> None:
  rng = random.Random(SEED)
  assemble = "src/lib/documents/reading/assemble.ts"
  totals_grid: list[list[object]] = [[{"total": t, "prepaidAmount": p}] for t in AMOUNTS for p in AMOUNTS]
  record_cases(assemble, "prepaidDeduction", "reading_prepaid_deduction", [*totals_grid, [None], ["x"], [{}], [[]]])
  record_cases(assemble, "countryFromVatIdentifier", "reading_vat_country", [[v] for v in VATS if not isinstance(v, int)])
  record_cases(assemble, "projectExtraction", "reading_project_extraction", [[extraction(rng)] for _ in range(600)] + [[None], ["x"], [[]], [{}]])
  fields = ["seller_name", "seller_legal_registration_identifier", "invoice_currency_code", "amount_due_for_payment", "invoice_issue_date", "vat_breakdown"]
  pool: list[object] = [
    None,
    UNDEFINED,
    "556677-8899",
    "5566778899",
    "Kafé  Exempel",
    " kafé exempel",
    "SEK",
    "sek",
    148,
    148.004,
    148.006,
    "148",
    0,
    [{"vat_category_rate": 25, "vat_category_taxable_amount": 100, "vat_category_tax_amount": 25}],
    [{"vat_category_rate": 25, "vat_category_taxable_amount": 100.004, "vat_category_tax_amount": 25}],
  ]
  same = [[field, a, b] for field in fields for a in pool for b in pool]
  record_cases(assemble, "sameValue", "reading_same_value", same)
  empty = {"item": None, "document": None, "peppol": None, "arkiv": None, "supplier": None}
  record_cases("src/lib/documents/reading/resolve.ts", "resolveDocumentReading", "reading_resolve", [[reading_inputs(rng)] for _ in range(600)] + [[empty]])


if __name__ == "__main__":
  record("documentHeldElsewhereReasonSv", "link_holder_reason_sv")
  record("documentHeldElsewhereReasonEn", "link_holder_reason_en")
  record_reading()
