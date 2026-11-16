"""Re-record bookkeeping.api.07's parity fixtures (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                  # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_bookkeeping_api07.py      # writes the *.expected.json.gz files

Covers, through bookkeeping_api07_oracle.ts: computeProposalLines over seeded proposals of every kind (category with
explicit, 'none' and default VAT and reverse-charge kinds, static templates, legacy counterpart pairs, line patterns
with VAT and ratio legs that under- and over-allocate, mismatched signs, SEK equivalents, underlag moms overrides);
proposalLinesToFormLines over the same proposals with settlement swaps, currency metadata and radtext;
staticTemplateToFormLines over the catalog templates; generateSlpLines; computeSuggestedPeriod, suggestSeedDate and
resolveCurrentPeriodId over seeded period sets (month-end and leap-day starts); buildSupplierPaymentClearingLines;
buildSupplierBankMatchLines over seeded supplier invoices and both plan kinds; and RESIDUAL_KINDS. The inputs are
seeded, so a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import calendar
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from record_bookkeeping_invoice_lines import BAGS, FORMS, _money, record

ORACLE = "parity:bookkeeping_api07_oracle.ts"
SEED = 20261117

CATEGORIES = [
  "expense_software",
  "expense_other",
  "expense_representation",
  "expense_bank_fees",
  "expense_travel",
  "expense_vehicle",
  "income_services",
  "income_products",
  "income_other",
  "private",
  "uncategorized",
]
VAT = [None, "none", "standard_25", "reduced_12", "reduced_6", "reverse_charge", "exempt", "export"]
RC_KINDS = [None, "eu_goods", "eu_services", "non_eu_services", "domestic_services"]
SUPPLIER_TYPES = [None, "eu_business", "non_eu_business", "swedish_business"]
TEMPLATE_IDS = [
  "travel_transport",
  "revenue_standard_25",
  "financial_tax_account",
  "telecom_mobile",
  "payment_fees_eu",
  "it_saas_eu",
  "it_cloud_hosting",
  "education_course",
  "private_expense",
  "representation_internal",
  "premises_rent",
  "private_withdrawal_ef",
  "shareholder_loan_received",
  "library:abc",
]


def _amount(rng: random.Random) -> float:
  return rng.choice((1, -1)) * _money(rng)


def _pattern(rng: random.Random) -> list[dict[str, object]]:
  side = rng.choice(("debit", "credit"))
  out: list[dict[str, object]] = []
  if rng.random() < 0.6:
    rate = rng.choice((0.25, 0.12, 0.06, 0))
    entry: dict[str, object] = {"account": rng.choice(("2641", "2611", "2621")), "type": "vat", "side": side, "vat_rate": rate}
    if rng.random() < 0.2:
      entry["ratio"] = 0.5
    out.append(entry)
  ratios = rng.choice(([1], [0.5, 0.5], [0.333, 0.333, 0.333], [0.3334, 0.3334, 0.3334], [0.7, 0.3], [0.6, 0.6]))
  for i, ratio in enumerate(ratios):
    out.append(
      {"account": rng.choice(("6110", "6212", "6991", "5420", "3001")), "type": rng.choice(("business", "business", "tax")), "side": side, "ratio": ratio}
    )
    if i == 0 and rng.random() < 0.1:
      out[-1]["side"] = "credit" if side == "debit" else "debit"
  return out


def _proposal(rng: random.Random) -> dict[str, object]:
  amount = _amount(rng)
  base: dict[str, object] = {"amount": amount, "entityType": rng.choice((None, *FORMS))}
  if rng.random() < 0.2:
    base["amountSek"] = round(amount * rng.choice((11.5, 10.25, 1)), 2)
  if rng.random() < 0.15:
    base["vatAmountSek"] = rng.choice((0, -1, round(abs(amount) * 0.2, 2), round(abs(amount) * 2, 2), 12.34))
  if rng.random() < 0.15:
    base["settlementAccount"] = rng.choice(("1930", "1932", "1940"))
  kind = rng.randrange(4)
  if kind == 0:
    base.update(
      {
        "category": rng.choice(CATEGORIES),
        "vatTreatment": rng.choice(VAT),
        "reverseChargeKind": rng.choice(RC_KINDS),
        "accountOverride": rng.choice((None, None, "4010", "4535", "6540", "3041", "2350")),
      }
    )
  elif kind == 1:
    pair = rng.choice((("6212", "1930"), ("1930", "3002"), ("6540", "1930"), ("4535", "1930"), ("5831", "1930"), ("1930", "3001"), ("1630", "1930")))
    base.update(
      {
        "templateDebitAccount": pair[0],
        "templateCreditAccount": pair[1],
        "templateVatRate": rng.choice((None, 0, 0.25, 0.12, 0.06)),
        "templateVatTreatment": rng.choice((None, "standard_25", "reverse_charge", "exempt")),
        "templateSupplierType": rng.choice(SUPPLIER_TYPES),
      }
    )
  elif kind == 2:
    pair = rng.choice((("6540", "1930"), ("6212", "1930"), ("1930", "3001"), ("6212", "2440"), ("4535", "1930"), ("1510", "3001"), ("6212", "6110")))
    base.update(
      {
        "templateDebitAccount": pair[0],
        "templateCreditAccount": pair[1],
        "templateVatTreatment": rng.choice((None, "standard_25", "reduced_12", "reverse_charge", "exempt")),
        "counterpartyLegacy": True,
      }
    )
  else:
    base["linePattern"] = _pattern(rng)
    if rng.random() < 0.5:
      pair = rng.choice((("4010", "2440"), ("1510", "3001"), ("6110", "1930")))
      base["templateDebitAccount"], base["templateCreditAccount"] = pair
  return base


def _form_opts(rng: random.Random) -> dict[str, object]:
  currency = rng.choice((None, "SEK", "EUR", "USD"))
  return {
    "settlementAccount": rng.choice((None, "1932", "1940", "")),
    "currency": currency,
    "foreignAmount": rng.choice((None, 10.5, 123.45)) if currency not in (None, "SEK") else None,
    "exchangeRate": rng.choice((None, 11.7571, 0, -1)) if currency not in (None, "SEK") else None,
    "businessLineDescription": rng.choice((None, "", "Intern representation")),
  }


def _periods(rng: random.Random) -> list[dict[str, str]]:
  starts = rng.choice(
    (
      [("2024-01-01", "2024-12-31"), ("2026-01-01", "2026-12-31")],
      [("2024-01-01", "2024-12-31"), ("2025-07-01", "2025-12-31")],
      [("2023-03-01", "2024-02-28")],
      [("2023-03-01", "2024-02-29")],
      [("2024-07-16", "2025-07-15")],
      [("2025-04-01", "2026-03-31")],
      [("2024-01-01", "2024-12-31"), ("2025-01-01", "2025-12-31")],
      [("2026-01-01", "2026-12-31"), ("2024-01-01", "2024-12-31"), ("2025-01-01", "2025-12-31")],
      [("2022-07-28", "2023-12-31"), ("2025-01-01", "2025-12-31")],
      [("2025-01-31", "2025-12-31")],
      [],
    )
  )
  return [{"id": f"p{i}", "period_start": s, "period_end": e} for i, (s, e) in enumerate(starts)]


def _date(rng: random.Random) -> str:
  return f"{rng.choice((2022, 2023, 2024, 2025, 2026, 2027))}-{rng.randint(1, 12):02d}-{rng.choice((1, 15, 28, 29, 30, 31)):02d}"


def _valid_date(rng: random.Random) -> str:
  while True:
    d = _date(rng)
    y, m, day = (int(x) for x in d.split("-"))
    if day <= calendar.monthrange(y, m)[1]:
      return d


def _supplier_item(rng: random.Random, i: int) -> dict[str, object]:
  line_total = rng.choice((800, 1000, 1234.56, 99.99, 10.005, 0.4, -50))
  rate = rng.choice((0.25, 0.12, 0.06, 0, None))
  item: dict[str, object] = {
    "id": f"item-{i}",
    "line_total": line_total,
    "account_number": rng.choice(("6110", "6212", "4535", "7412", "3740", "5420")),
    "vat_rate": rate,
    "vat_amount": rng.choice((None, 0, round(line_total * (rate or 0), 2))),
    "reverse_charge_rate": rng.choice((None, None, 0.12)),
  }
  if item["account_number"] == "7412" and rng.random() < 0.7:
    item["apply_slp"] = True
  bag = rng.choice(BAGS)
  if bag is not None:
    item["dimensions"] = bag
  return item


def _supplier_invoice(rng: random.Random) -> dict[str, object]:
  currency = rng.choice(("SEK", "SEK", "SEK", "EUR"))
  items = [_supplier_item(rng, i) for i in range(rng.randint(1, 3))]
  total = round(sum(float(it["line_total"]) + float(it["vat_amount"] or 0) for it in items), 2)  # type: ignore[arg-type]
  if rng.random() < 0.3:
    total = round(total + rng.choice((0.25, -0.44, 0.5)), 2)
  invoice: dict[str, object] = {
    "id": "si-1",
    "supplier_invoice_number": rng.choice(("LF-001", "77")),
    "arrival_number": rng.randint(1, 99),
    "currency": currency,
    "exchange_rate": rng.choice((None, 11, 11.5, 0)) if currency != "SEK" else None,
    "total": total,
    "vat_treatment": rng.choice(("standard_25", "standard_25", "reverse_charge", "exempt", "export", None)),
    "reverse_charge": rng.random() < 0.3,
    "ore_rounding": rng.choice((None, True, False)),
    "items": items,
    "supplier": rng.choice((None, {"name": "Leverantor AB", "supplier_type": rng.choice(("swedish_business", "eu_business", "non_eu_business", None))})),
  }
  bag = rng.choice(BAGS)
  if bag is not None:
    invoice["default_dimensions"] = bag
  return invoice


def _booking(rng: random.Random, invoice: dict[str, object]) -> dict[str, object]:
  total = float(invoice["total"])  # type: ignore[arg-type]
  fee = rng.choice((None, 0, 10, 12.5))
  if rng.random() < 0.4:
    return {"kind": "cash", "settledBankSek": rng.choice((round(total, 2), round(total * 11.3, 2), round(total), round(total + 0.37, 2))), "bankFeeSek": fee}
  if rng.random() < 0.5:
    return {
      "kind": "clearing",
      "paymentAmount": rng.choice((round(total), round(total, 2), round(total - 0.44, 2), round(total / 2, 2))),
      "sekClearingDebt": total,
      "bankFeeSek": fee,
    }
  return {"kind": "clearing", "paymentAmount": round(total * 11, 2), "exchangeRateDifference": rng.choice((None, 0, 50, -12.34)), "bankFeeSek": fee}


def main() -> None:
  rng = random.Random(SEED)
  record("residualKinds", [[]], "api07_residual_kinds.expected.json.gz", ORACLE)
  record("proposalLines", [[_proposal(rng)] for _ in range(1500)], "proposal_lines.expected.json.gz", ORACLE)
  record("formLines", [[_proposal(rng), _form_opts(rng)] for _ in range(600)], "proposal_form_lines.expected.json.gz", ORACLE)
  record(
    "staticTemplate",
    [[tid, rng.choice((0, 376, 1250, -99.99, 10.005, 5000)), rng.choice((None, *FORMS))] for tid in TEMPLATE_IDS[:-1] for _ in range(12)],
    "proposal_static_template.expected.json.gz",
    ORACLE,
  )
  record("slp", [[rng.choice((0, -5, 0.01, 0.02, 103, 1000.01, 10000, 1234.56, _money(rng)))] for _ in range(300)], "slp_lines.expected.json.gz", ORACLE)
  record("suggest", [[_valid_date(rng), _periods(rng)] for _ in range(400)], "suggest_fiscal_period.expected.json.gz", ORACLE)
  record("seed", [[_periods(rng), _valid_date(rng)] for _ in range(100)], "suggest_seed_date.expected.json.gz", ORACLE)
  record("current", [[_periods(rng), _valid_date(rng)] for _ in range(150)], "resolve_current_period_id.expected.json.gz", ORACLE)
  record(
    "clearing",
    [
      [
        {
          "apSek": ap,
          "bankSek": rng.choice((ap, round(ap), round(ap - 0.44, 2), round(ap + 0.5, 2), round(ap / 2, 2))),
          "paymentAccount": rng.choice(("1930", "1940")),
          "bankFeeSek": rng.choice((None, 0, 10, 2.505)),
        }
      ]
      for ap in (rng.choice((1000, 1234.44, 0.5, 99.99, _money(rng))) for _ in range(300))
    ],
    "supplier_payment_clearing_lines.expected.json.gz",
    ORACLE,
  )
  bank_cases = []
  for _ in range(600):
    invoice = _supplier_invoice(rng)
    bank_cases.append([invoice, _booking(rng, invoice), rng.choice(("1930", "1940", ""))])
  record("bankMatch", bank_cases, "supplier_bank_match_lines.expected.json.gz", ORACLE)


if __name__ == "__main__":
  main()
