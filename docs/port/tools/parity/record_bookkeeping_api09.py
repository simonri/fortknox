"""Re-record bookkeeping.api.09's parity fixtures (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                  # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_bookkeeping_api09.py      # writes the *.expected.json.gz files

Covers lib/bookkeeping/vat-entries.ts' last exports (REVERSE_CHARGE_KINDS, REVERSE_CHARGE_TREATMENT_KINDS,
isReverseChargeKind, reverseChargeKindRuta), lib/bookkeeping/vat-registration.ts' supplier-invoice half
(sellerVatIsCost, foldSellerVatIntoCost over seeded line sets with awkward öre amounts, discounts and zero lines,
sellerVatAsCostNote) and lib/bookkeeping/voucher-series-resolver.ts (VOUCHER_SERIES_PRESETS, voucherSeriesLabel,
buildVoucherSeriesOptions, isStandardVoucherSeriesMap, applyDefaultSeriesToMap, formatVoucher), through
bookkeeping_api09_oracle.ts for the values and the two wrapped functions. The inputs are seeded, so a re-record
against the same Accounted commit reproduces the files byte for byte.
"""

import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from record_bookkeeping_invoice_lines import _money, record

ORACLE = "parity:bookkeeping_api09_oracle.ts"
VAT_ENTRIES = "src/lib/bookkeeping/vat-entries.ts"
VAT_REGISTRATION = "src/lib/bookkeeping/vat-registration.ts"
RESOLVER = "src/lib/bookkeeping/voucher-series-resolver.ts"
SEED = 20261119

STANDARD = {
  "manual": "A",
  "bank_transaction": "A",
  "invoice_created": "B",
  "credit_note": "B",
  "reminder_fee": "B",
  "invoice_paid": "C",
  "invoice_cash_payment": "C",
  "rot_rut_payout": "C",
  "rot_rut_reclaim": "C",
  "supplier_invoice_registered": "D",
  "supplier_credit_note": "D",
  "supplier_invoice_privately_paid": "D",
  "supplier_invoice_paid": "E",
  "supplier_invoice_cash_payment": "E",
  "accrual": "H",
  "year_end": "I",
  "result_appropriation": "I",
  "salary_payment": "K",
  "webshop_order": "L",
  "vat_settlement": "M",
  "opening_balance": "A",
  "currency_revaluation": "A",
  "inbox_item": "A",
  "import": "A",
  "system": "A",
  "storno": "A",
  "correction": "A",
  "stripe_payout": "A",
  "expense_claim": "A",
  "expense_payout": "A",
}
LETTERS = ["A", "B", "K", "L", "N", "Q", "Z", "a", "", " ", "AB", "1", "Ö"]


def _line(rng: random.Random) -> dict[str, object]:
  rate = rng.choice((0.25, 0.12, 0.06, 0, 0))
  qty = rng.choice((1, 2, 3, 0.5, 10))
  total = _money(rng) * rng.choice((1, 1, 1, -1))
  if rng.random() < 0.08:
    total = 0
  # `+ 0.0` keeps a -0.0 (a negative total at rate 0) out of the inputs: JSON cannot carry its sign untagged.
  vat = round(total * rate, 2) + 0.0 if rng.random() < 0.85 else rng.choice((0, 12.01, 0.01, -25))
  unit = round(total / qty, 2) if qty else total
  return {"line_number": 1, "account_number": rng.choice(("5010", "6540", "4010")), "quantity": qty, "unit_price": unit, "line_total": total, "vat_rate": rate, "vat_amount": vat}


def _series_map(rng: random.Random) -> object:
  kind = rng.randrange(6)
  if kind == 0:
    return None
  if kind == 1:
    return dict(STANDARD)
  if kind == 2:
    return {**STANDARD, "future_type": "Q"}
  if kind == 3:
    m = dict(STANDARD)
    m[rng.choice(list(STANDARD))] = rng.choice(("A", "Z", "", "b"))
    return m
  if kind == 4:
    m = dict(STANDARD)
    del m[rng.choice(list(STANDARD))]
    return m
  return {k: rng.choice(("A", "B", "V")) for k in rng.sample(list(STANDARD), rng.randint(0, 6))}


def _labels(rng: random.Random) -> object:
  if rng.random() < 0.3:
    return None
  return {rng.choice(LETTERS): rng.choice(("Lön", " Lön ", "", "   ", "Utlägg", "x")) for _ in range(rng.randint(0, 4))}


def main() -> None:
  rng = random.Random(SEED)
  record("ownerValues", [[]], "api09_owner_values.expected.json.gz", ORACLE)
  kinds = ["eu_goods", "eu_services", "non_eu_services", "domestic_services", "reverse_charge", "", None, 5, "EU_GOODS", "eu_goods ", "domestic"]
  record("isReverseChargeKind", [[k] for k in kinds], "api09_is_reverse_charge_kind.expected.json.gz", VAT_ENTRIES)
  record("reverseChargeKindRuta", [[k] for k in kinds[:4] + ["other"]], "api09_reverse_charge_kind_ruta.expected.json.gz", VAT_ENTRIES)

  record("sellerVatIsCost", [[flag, rc] for flag in (True, False, None) for rc in (True, False)], "api09_seller_vat_is_cost.expected.json.gz", VAT_REGISTRATION)
  record("foldSellerVatIntoCost", [[[_line(rng) for _ in range(rng.randint(0, 5))]] for _ in range(400)], "api09_fold_seller_vat.expected.json.gz", VAT_REGISTRATION)
  record("sellerVatAsCostNote", [[rng.choice((0, _money(rng), -_money(rng))), _money(rng)] for _ in range(100)], "api09_seller_vat_note.expected.json.gz", VAT_REGISTRATION)

  record("seriesLabel", [[rng.choice(LETTERS), _labels(rng), rng.random() < 0.2] for _ in range(200)], "api09_voucher_series_label.expected.json.gz", ORACLE)
  record(
    "seriesOptions",
    [[_labels(rng), [rng.choice([*LETTERS, None, 7, "N"]) for _ in range(rng.randint(0, 6))]] for _ in range(200)],
    "api09_voucher_series_options.expected.json.gz",
    ORACLE,
  )
  record("isStandardVoucherSeriesMap", [[_series_map(rng)] for _ in range(100)], "api09_is_standard_series_map.expected.json.gz", RESOLVER)
  record(
    "applyDefaultSeriesToMap",
    [[_series_map(rng), rng.choice(("A", "B")), rng.choice(("A", "V"))] for _ in range(100)],
    "api09_apply_default_series.expected.json.gz",
    RESOLVER,
  )
  entries = [
    {"voucher_series": rng.choice(("A", "b", "", None, "K")), "voucher_number": rng.choice((None, 0, 1, 12, 341, 100000))} for _ in range(60)
  ] + [{}, {"voucher_number": 5}]
  record("formatVoucher", [[e] for e in entries], "api09_format_voucher.expected.json.gz", RESOLVER)


if __name__ == "__main__":
  main()
