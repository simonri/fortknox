"""Re-record bookkeeping.api.07's parity fixtures (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                  # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_bookkeeping_api07.py      # writes the *.expected.json.gz files

Covers, through bookkeeping_api07_oracle.ts: proposalLinesToFormLines over seeded proposal lines with settlement swaps,
currency metadata and radtext (computeProposalLines and staticTemplateToFormLines are gone at f55bc8614);
generateSlpLines; computeSuggestedPeriod, suggestSeedDate and
resolveCurrentPeriodId over seeded period sets (month-end and leap-day starts); buildSupplierPaymentClearingLines;
buildSupplierBankMatchLines over seeded supplier invoices, both plan kinds and the company's momskoder; and RESIDUAL_KINDS. The inputs are
seeded, so a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import calendar
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from record_bookkeeping_invoice_lines import BAGS, _money, record

ORACLE = "parity:bookkeeping_api07_oracle.ts"
SEED = 20261117


def _form_lines(rng: random.Random) -> list[dict[str, object]]:
  lines: list[dict[str, object]] = [
    {
      "side": rng.choice(("debet", "kredit")),
      "account": rng.choice(("5420", "2641", "2645", "2614", "4535", "4598", "1930", "3740")),
      "amount": rng.choice((_money(rng), 10.005, 1.005, 0, 100)),
    }
    for _ in range(rng.randint(0, 5))
  ]
  if rng.random() < 0.85:
    lines.append(
      {
        "side": rng.choice(("debet", "kredit")),
        "account": rng.choice(("1930", "1934", "1910", "1999", "1510", "2440", "2890", "2012")),
        "amount": _money(rng),
        "settlement": rng.choice((True, True, True, False)),
      }
    )
  return lines


def _form_opts(rng: random.Random) -> dict[str, object]:
  currency = rng.choice((None, "SEK", "EUR", "USD"))
  return {
    "settlementAccount": rng.choice((None, "1932", "1940", "")),
    "currency": currency,
    "foreignAmount": rng.choice((None, 10.5, 123.45)) if currency not in (None, "SEK") else None,
    "exchangeRate": rng.choice((None, 11.7571, 0, -1)) if currency not in (None, "SEK") else None,
    "lineDescription": rng.choice((None, "", "Intern representation")),
    "settlementLineDescription": rng.choice((None, "", "Företagskonto")),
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
  return {
    "kind": "clearing",
    "paymentAmount": round(total * 11, 2),
    "exchangeRateDifference": rng.choice((None, 0, 50, -12.34)),
    "bankFeeSek": fee,
    "apInInvoiceCurrency": rng.choice((None, total, round(total / 3, 3))),
  }


# The company's momskoder: 6212 reports its own reverse-charge basis, 5420 a Swedish rate, the rest none.
MOMSKODER = {
  "6212": {"default_vat_treatment": "reverse_charge_eu_services", "default_vat_rate": None},
  "5420": {"default_vat_treatment": "standard_25", "default_vat_rate": 0.25},
}


def main() -> None:
  rng = random.Random(SEED)
  record("residualKinds", [[]], "api07_residual_kinds.expected.json.gz", ORACLE)
  record("formLines", [[_form_lines(rng), _form_opts(rng)] for _ in range(600)], "proposal_form_lines.expected.json.gz", ORACLE)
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
    bank_cases.append([invoice, _booking(rng, invoice), rng.choice(("1930", "1940", "1910")), MOMSKODER])
  record("bankMatch", bank_cases, "supplier_bank_match_lines.expected.json.gz", ORACLE)


if __name__ == "__main__":
  main()
