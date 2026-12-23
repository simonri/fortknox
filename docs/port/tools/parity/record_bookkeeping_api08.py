"""Re-record bookkeeping.api.08's parity fixtures (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                  # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_bookkeeping_api08.py      # writes the *.expected.json.gz files

Covers, through bookkeeping_api08_oracle.ts: the supplier-invoice registration verifikat
(buildSupplierInvoiceRegistrationEntryInput) and the supplier credit note (createSupplierCreditNoteEntry) over seeded
invoices of every supplier type, currency (with and without a rate), VAT treatment, reverse charge, SLP, accrual,
dimension bag, momskod in the kontoplan and no open period, the credit note with and without the original's payable;
buildSupplierInvoicePrivatelyPaidLines and largestExpenseAccount; buildTransactionEntryLines (every branch,
a refusal recorded as the throw) and transactionBusinessEvent; resolveSupplierPaymentSek (the
ledger's answer in the case) and supplierPaymentSekInputIssue; applyVatAmountOverride (a
refusal recorded as the throw); applyTemplate, deriveTemplateLinesFromBooking, convertLibraryToBookingTemplate and
getTemplateScope; groupForAccount, libraryTemplateGroup, deriveLibraryCategory; sourceTypeForTemplateCategory. The
inputs are seeded, each fixture from its own generator, so a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from record_bookkeeping_api07 import MOMSKODER, _supplier_invoice
from record_bookkeeping_invoice_lines import _money, record

ORACLE = "parity:bookkeeping_api08_oracle.ts"
SEED = 20261118

SUPPLIER_TYPES = ["swedish_business", "eu_business", "non_eu_business", "private", "unknown"]
CATEGORIES = ["eu_trade", "tax_account", "private_transfer", "salary", "representation", "year_end", "vat", "financial", "other"]
# 4057 reports ruta 20 itself, at 12 %.
CHART = {**MOMSKODER, "4057": {"default_vat_treatment": "reverse_charge_eu_goods", "default_vat_rate": 0.12}}
TEMPLATE_ACCOUNTS = ["4598", "1930", "1510", "1630", "2013", "2018", "2440", "2611", "2614", "2641", "2645", "2650", "2710", "3001", "3308", "4535", "5420", "6072", "6540", "7010", "8410", "8811", "2110"]


def _supplier(rng: random.Random, negative: float = 0.15) -> dict[str, object]:
  invoice = _supplier_invoice(rng)
  invoice["invoice_date"] = rng.choice(("2026-06-01", "2025-12-31"))
  invoice["delivery_date"] = rng.choice((None, None, "2026-04-02", "2026-05-30", "2025-10-31"))
  invoice["reverse_charge_kind"] = rng.choice((None, "eu_goods"))
  invoice["is_self_billed"] = rng.random() < 0.1
  if rng.random() < 0.1:
    invoice["supplier_invoice_number"] = None
  invoice["id"] = rng.choice(("si-1", "si-credit-1"))
  for item in invoice["items"]:  # type: ignore[attr-defined]
    if rng.random() < negative:
      item["line_total"] = -float(item["line_total"])
      if item["vat_amount"]:
        item["vat_amount"] = -float(item["vat_amount"])
    if rng.random() < 0.15:
      item["accrual_period_start"] = "2026-01-01"
      item["accrual_period_end"] = "2026-12-31"
      item["accrual_balance_account"] = rng.choice((None, "1730", "1790"))
    if rng.random() < 0.15:
      item["account_number"] = rng.choice(("6310", "5010", "4425", "4531", "4057"))
  return invoice


def _entry_case(rng: random.Random, negative: float = 0.15) -> list[object]:
  invoice = _supplier(rng, negative)
  return [
    rng.choice(("period-1", "period-1", "period-1", None)),
    invoice,
    invoice.pop("items"),
    rng.choice(SUPPLIER_TYPES),
    rng.choice((None, "Leverantör AB")),
    rng.choice((CHART, CHART, {})),
  ]


def _credit_case(rng: random.Random) -> list[object]:
  case = _entry_case(rng, 0.3)
  invoice: dict[str, object] = case[1]  # type: ignore[assignment]
  payable = round(sum(float(i["line_total"]) + float(i["vat_amount"] or 0) for i in case[2]) * float(invoice["exchange_rate"] or 1), 2)  # type: ignore[attr-defined]
  return [*case, rng.choice((None, None, payable, round(payable + 0.6, 2), round(payable - 5.55, 2)))]


def _payment_sek_case(rng: random.Random) -> list[object]:
  remaining = _money(rng)
  rate = rng.choice((9.6414, 11.5, 0.0963, None))
  sek = round(remaining * (rate or 1), 2)
  invoice = {
    "id": "si-1",
    "currency": rng.choice(("USD", "USD", "USD", "SEK", None)),
    "exchange_rate": rate,
    "paid_amount": 0,
    "remaining_amount": remaining,
    "registration_journal_entry_id": rng.choice(("je-1", "je-1", None)),
  }
  payment: dict[str, object] = {"amount": rng.choice((remaining, round(remaining / 3, 2), round(remaining - 0.004, 3), round(remaining - 0.006, 3)))}
  stated = rng.random()
  if stated < 0.4:
    payment["amountSek"] = rng.choice((sek, round(sek + 3.45, 2), round(sek / 3, 2)))
  elif stated < 0.6:
    payment["exchangeRateDifference"] = rng.choice((0, -2, 12.34))
  if rng.random() < 0.3:
    payment["pendingRegistrationPayableSek"] = round(sek + rng.choice((0, 0.01, -0.02)), 2)
  carried = rng.choice(
    (
      {"ok": True, "sek": round(sek + rng.choice((0, 0.01, -0.03, 1.5)), 2)},
      {"ok": True, "sek": sek},
      {"ok": False, "reason": "registration_voucher_not_live"},
      {"ok": False, "reason": "ledger_rate_mismatch", "expected_sek": sek, "ledger_sek": round(sek / 2, 2)},
      None,
    )
  )
  return [invoice, payment, carried]


def _vat_result(rng: random.Random, expense: bool) -> dict[str, object]:
  lines = []
  if rng.random() < 0.85:
    if expense:
      lines.append({"account_number": rng.choice(("2641", "2641", "2645")), "debit_amount": 246.19, "credit_amount": 0, "description": "Ingående moms 25%"})
    else:
      lines.append({"account_number": rng.choice(("2611", "2621", "2631", "2641")), "debit_amount": 0, "credit_amount": 50, "description": "Utgående moms"})
  if rng.random() < 0.3:
    lines.insert(0, {"account_number": rng.choice(("2614", "1930", "2641")), "debit_amount": rng.choice((0, 25)), "credit_amount": rng.choice((0, 25)), "description": "Annan"})
  return {
    "rule": None,
    "debit_account": "5020",
    "credit_account": "1930",
    "risk_level": "LOW",
    "confidence": 1,
    "requires_review": False,
    "default_private": False,
    "description": "El",
    "vat_lines": lines,
  }


def _tx(rng: random.Random) -> dict[str, object]:
  amount = rng.choice((-1, -1, 1)) * _money(rng)
  currency = rng.choice(("SEK", "SEK", "EUR"))
  return {
    "id": "tx-1",
    "date": "2026-06-01",
    "description": "Rad",
    "amount": amount,
    "currency": currency,
    "amount_sek": round(amount * 11.2, 2) if currency != "SEK" and rng.random() < 0.5 else None,
    "exchange_rate": rng.choice((None, 11, 11.5)) if currency != "SEK" else None,
  }


def _override_case(rng: random.Random) -> list[object]:
  tx = _tx(rng)
  amount = abs(float(tx["amount"]))  # type: ignore[arg-type]
  vat = rng.choice((round(amount * 0.2, 2), round(amount * 0.1, 2), round(amount * 0.19, 2), round(amount * 0.2 + 0.01, 2), 0, -5, 9999))
  treatment = rng.choice(("standard_25", "standard_25", "reduced_12", "reduced_6", "reverse_charge", "exempt", None))
  return [_vat_result(rng, float(tx["amount"]) < 0), tx, treatment, vat]  # type: ignore[arg-type]


def _lines_case(rng: random.Random) -> list[object]:
  """A bank row and a mapping: single pair, private or line pattern, some with lines that do not balance."""
  tx = _tx(rng)
  expense = float(tx["amount"]) < 0  # type: ignore[arg-type]
  result = _vat_result(rng, expense)
  if not expense:
    result.update(debit_account="1930", credit_account=rng.choice(("3001", "6540")))
  shape = rng.random()
  if shape < 0.15:
    result["default_private"] = True
  elif shape < 0.45:
    rate = float(tx["exchange_rate"] or 0) if tx["amount_sek"] is None else 1
    gross = abs(float(tx["amount_sek"] or tx["amount"])) * (rate if tx["currency"] != "SEK" else 1)  # type: ignore[arg-type]
    vat = round(gross * 0.2, 2)
    net = round(gross - vat, 2) + rng.choice((0, 0, 0, 1))
    result["all_lines_complete"] = True
    result["vat_lines"] = [
      {"account_number": account, "debit_amount": x if expense else 0, "credit_amount": 0 if expense else x, "description": rng.choice(("Rad", "")), **extra}
      for account, x, extra in (("5410", net, {"business_line": True, "dimensions": rng.choice((None, {"1": "KS1"}))}), ("2641", vat, {}))
    ]
  if rng.random() < 0.3:
    result["dimensions"] = {"6": "P001"}
  return [tx, result]


def _event_case(rng: random.Random) -> list[object]:
  tx, result = _lines_case(rng)
  assert isinstance(tx, dict) and isinstance(result, dict)
  tx["document_id"] = rng.choice((None, "doc-1"))
  result["rule"] = rng.choice((None, None, {"id": "rule-1"}))
  if rng.random() < 0.3:
    result["template_id"] = "it_software"
  context: dict[str, object] = {}
  for key, values in {
    "category": ("expense_software", "income_services", "private", "uncategorized", None),
    "source": ("category", "counterpartyTemplate"),
    "vatTreatment": ("standard_25", None),
    "linkBasis": (None, {"link_basis": "user_created", "link_evidence": None}, {"link_basis": "agent", "link_evidence": {"pending_operation_id": "op-1"}}),
    "inboxItemId": ("inbox-1", None),
    "proposalId": ("prop-1",),
    "templateId": ("tmpl-1", None),
    "counterpartyTemplateId": ("cp-1",),
  }.items():
    if rng.random() < 0.6:
      context[key] = rng.choice(values)
  return [tx, result, context, "rules.1+abc"]


def _template_line(rng: random.Random) -> dict[str, object]:
  kind = rng.choice(("business", "settlement", "vat"))
  line: dict[str, object] = {"account": rng.choice(TEMPLATE_ACCOUNTS), "label": rng.choice(("Kostnad", "Bank", "Moms")), "side": rng.choice(("debit", "credit")), "type": kind}
  if kind == "vat":
    line["vat_rate"] = rng.choice((0.25, 0.12, 0.06, 0, None))
  if rng.random() < 0.7:
    line["ratio"] = rng.choice((1, 0.5, 0.7, 0.3, 0.3333, 0.25))
  if rng.random() < 0.3:
    line["dimensions"] = rng.choice(({"1": "KS01"}, {"6": "P001", "1": " "}, {}))
  return line


def _row(rng: random.Random) -> dict[str, object]:
  amount = rng.choice(("100", "807.99", "202.00", "96.40", "385.40", "481.80", "0", "", "abc", "12abc", "-50", " 10.5", "1e3", "1120", "100", "25"))
  debit = rng.random() < 0.5
  row: dict[str, object] = {
    "account_number": rng.choice(("1930", "2641", "2614", "2645", "5420", "2893", "6540", "19", "", " 1630 ", "26", "5830", "4535", "4598", "1580")),
    "debit_amount": amount if debit else rng.choice(("", "0")),
    "credit_amount": "" if debit else amount,
  }
  if rng.random() < 0.3:
    row["dimensions"] = rng.choice(({"1": "KS01"}, {"06": " P001 "}, {}))
  return row


def _library(rng: random.Random) -> dict[str, object]:
  return {
    "id": "tpl-1",
    "company_id": "co-1",
    "team_id": None,
    "created_by": None,
    "name": "Mall",
    "description": rng.choice(("", "Beskrivning")),
    "category": rng.choice(CATEGORIES),
    "entity_type": rng.choice(("all", "aktiebolag", None)),
    "lines": None if rng.random() < 0.05 else [_template_line(rng) for _ in range(rng.randint(0, 4))],
    "is_system": False,
    "is_active": True,
    "created_at": "",
    "updated_at": "",
  }


def _rng(name: str) -> random.Random:
  return random.Random(f"{SEED}:{name}")


def main() -> None:
  record("registration", [_entry_case(rng) for rng in [_rng("registration")] for _ in range(700)], "api08_supplier_registration.expected.json.gz", ORACLE)
  record("creditNote", [_credit_case(rng) for rng in [_rng("creditNote")] for _ in range(500)], "api08_supplier_credit_note.expected.json.gz", ORACLE)
  private_cases = []
  rng = _rng("privatelyPaid")
  for _ in range(300):
    invoice = _supplier(rng)
    private_cases.append([invoice, invoice.pop("items"), rng.choice(("2893", "2018", "2820")), rng.choice(("Utlägg", "Faktura LF-001, Pressbyrån (ankomstnr 1)")), rng.choice((*SUPPLIER_TYPES, None)), rng.choice((CHART, {}))])
  # Sums that drift in doubles (0.1 + 0.2), so the per-bucket and per-rate roundOre are exercised.
  drift_items = [
    {"id": "d1", "line_total": 0.1, "account_number": "6110", "vat_rate": 0.25, "vat_amount": 0.1},
    {"id": "d2", "line_total": 0.2, "account_number": "6110", "vat_rate": 0.25, "vat_amount": 0.2},
    {"id": "d3", "line_total": 1.005, "account_number": "6212", "vat_rate": 0.12, "vat_amount": None},
  ]
  for liability in ("2893", "2018"):
    private_cases.append([{"id": "si-1", "currency": "SEK", "vat_treatment": "standard_25", "default_dimensions": None}, drift_items, liability, "Utlägg", None, {}])
  record("privatelyPaid", private_cases, "api08_privately_paid_lines.expected.json.gz", ORACLE)
  rng = _rng("largestExpense")
  record("largestExpense", [[_supplier(rng)["items"]] for _ in range(150)] + [[[]]], "api08_largest_expense_account.expected.json.gz", ORACLE)
  rng = _rng("transactionLines")
  record("transactionLines", [_lines_case(rng) for _ in range(600)], "api08_transaction_entry_lines.expected.json.gz", ORACLE)
  rng = _rng("transactionEvent")
  record("transactionEvent", [_event_case(rng) for _ in range(400)], "api08_transaction_business_event.expected.json.gz", ORACLE)
  rng = _rng("paymentSek")
  record("paymentSek", [_payment_sek_case(rng) for _ in range(500)], "api08_supplier_payment_sek.expected.json.gz", ORACLE)
  record(
    "inputIssue",
    [
      [{"currency": c, "amountSek": a, "exchangeRateDifference": d, "hasLines": h}]
      for c in (None, "SEK", "USD")
      for a in (None, 0, 365)
      for d in (None, 0, -2)
      for h in (None, False, True)
    ],
    "api08_supplier_payment_sek_input_issue.expected.json.gz",
    ORACLE,
  )
  rng = _rng("vatOverride")
  record(
    "vatOverride",
    [_override_case(rng) for _ in range(500)],
    "api08_vat_amount_override.expected.json.gz",
    ORACLE,
  )
  rng = _rng("template")
  record("template", [[[_template_line(rng) for _ in range(rng.randint(1, 5))], rng.choice((10000, 807.99, 333.33, 1250, 4999.99, _money(rng)))] for _ in range(400)], "api08_apply_template.expected.json.gz", ORACLE)
  rng = _rng("deriveTemplate")
  record(
    "deriveTemplate",
    [[[_row(rng) for _ in range(rng.randint(0, 5))], rng.choice((None, {}, {"5420": " Programvaror ", "2641": "Moms", "1930": ""}))] for _ in range(500)],
    "api08_derive_template_lines.expected.json.gz",
    ORACLE,
  )
  rng = _rng("convertLibrary")
  record("convertLibrary", [[_library(rng)] for _ in range(400)], "api08_convert_library_template.expected.json.gz", ORACLE)
  record(
    "scope",
    [[{"is_system": s, "team_id": t, "company_id": c}] for s in (True, False) for t in (None, "team-1") for c in (None, "co-1")],
    "api08_template_scope.expected.json.gz",
    ORACLE,
  )
  # Every range edge of groupForAccount and its neighbours, then a sample of the rest.
  edges = (1000, 1200, 1299, 1630, 2000, 2500, 2599, 2650, 2700, 2799, 3000, 4000, 5000, 5399, 5400, 5420, 5421, 5499, 5500, 5599, 5600, 5699, 5700, 5899, 5900, 5999, 6000, 6069, 6070, 6079, 6080, 6199, 6200, 6299, 6300, 6399, 6400, 6499, 6500, 6569, 6570, 6579, 6580, 6599, 6600, 6899, 6900, 6999, 7000, 8000, 8399, 8400, 8499, 8800, 8999)
  accounts = sorted({f"{e + d:04d}" for e in edges for d in (-1, 0, 1)}) + [f"{n:04d}" for n in range(0, 10000, 7)] + ["1630", "2650", "2018", "5420", "5421", "6070", "6079", "6570", "8800", "8999", "84", "", " 5010 ", "abcd", None]
  record("accountGroup", [[a] for a in accounts], "api08_group_for_account.expected.json.gz", ORACLE)
  rng = _rng("libraryGroup")
  record("libraryGroup", [[_library(rng)] for _ in range(400)], "api08_library_template_group.expected.json.gz", ORACLE)
  rng = _rng("libraryCategory")
  record("libraryCategory", [[_library(rng)["lines"]] for _ in range(400)], "api08_derive_library_category.expected.json.gz", ORACLE)
  record("sourceType", [[c] for c in (*CATEGORIES, None)], "api08_template_source_type.expected.json.gz", ORACLE)


if __name__ == "__main__":
  main()
