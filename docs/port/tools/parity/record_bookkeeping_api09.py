"""Re-record bookkeeping.api.09's parity fixtures (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                  # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_bookkeeping_api09.py      # writes the *.expected.json.gz files

Covers every export of lib/bookkeeping/vat-entries.ts the chunk closed: the owner values (REVERSE_CHARGE_KINDS,
REVERSE_CHARGE_TREATMENT_KINDS, DEFAULT_REVERSE_CHARGE_KIND, RC_BASIS_OFFSET_ACCOUNT, the RC_BASIS_ACCOUNTS,
REVERSE_CHARGE_VAT_ACCOUNTS and GENERATED_VAT_ACCOUNTS sets, and their predicates isReverseChargeBasisAccount,
isReverseChargeBasisLeg, isReverseChargeVatAccount and isGeneratedVatAccount over a dense account corpus), isReverseChargeKind, reverseChargeKindRuta, reverseChargeKindForSupplierType,
getVatRate (unknown treatments included), resolveReverseChargeRate, costAccountReportsRcBasis (both the no-row
44xx/45xx branch and the chart-row branch over every account treatment), and the line generators
(generateSalesVatLines, generateReverseChargePurchaseLines, generateReverseChargeBasisLines, generateInputVatLine)
and extractNetAmount / extractVatAmount over seeded awkward öre amounts and rates; lib/bookkeeping/vat-registration.ts
(NO_VAT_TREATMENT, isNotVatRegistered, vatTreatmentForRegistration, sellerVatIsCost, foldSellerVatIntoCost over seeded line sets with
awkward öre amounts, discounts and zero lines, sellerVatAsCostNote) and lib/bookkeeping/voucher-series-resolver.ts
(VOUCHER_SERIES_PRESETS, voucherSeriesLabel, buildVoucherSeriesOptions, isStandardVoucherSeriesMap,
resolveDefaultSeriesForSource, applyDefaultSeriesToMap, formatVoucher, parseVoucher with digit strings past the
double range), through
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
UNDEFINED = {"$undefined": True}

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


TREATMENTS = ["standard_25", "reduced_12", "reduced_6", "reverse_charge", "export", "exempt"]
ACCOUNT_TREATMENTS = [
  "standard_25", "reduced_12", "reduced_6", "exempt", "reverse_charge_domestic", "reverse_charge_eu_goods",
  "reverse_charge_eu_services", "reverse_charge_non_eu_services", "export_goods", "export_services", "vmb",
  "rental_voluntary", "oss", "triangulation_eu_goods", "own_use", "import_goods",
]  # fmt: skip
ODD_TREATMENTS = ["", None, "STANDARD_25", "standard_25 ", "reverse_charge_eu_goods", "none", "mixed", 25, 0]
KINDS = ["eu_goods", "eu_services", "non_eu_services", "domestic_services"]
SUPPLIER_TYPES = ["eu_business", "non_eu_business", "swedish_business"]
RATES = [0.25, 0.12, 0.06, 0, 0.2, 0.1, 1, 0.255, 0.07]
ACCOUNTS = [
  "4515", "4516", "4517", "4518", "4531", "4534", "4535", "4538", "4415", "4425", "4427", "4400", "4599", "4598",
  "4600", "4300", "5010", "6540", "6990", "3011", "1930", "2614", "8000", "9999", "0", "", "45", "45000", "4a35",
  "x4535", "4535 ", "٤٥٣٥",
]  # fmt: skip


def _amount(rng: random.Random) -> float:
  """A seeded amount: _money's awkward öre values, signed, with zeros and sub-öre fractions now and then."""
  kind = rng.randrange(8)
  if kind == 0:
    return 0
  if kind == 1:
    return -_money(rng)
  if kind == 2:
    return rng.choice((0.004, 0.005, 0.015, 0.045, 1.115, 2.345, 1e-7, 123456789.125))
  return _money(rng)


def _rate(rng: random.Random) -> object:
  return rng.choice(RATES)


def _sales_config(rng: random.Random) -> dict[str, object]:
  treatment = rng.choice(TREATMENTS + ODD_TREATMENTS)
  return {"vatTreatment": treatment, "baseAmount": _amount(rng), "direction": rng.choice(("sales", "purchase"))}


def _rc_item(rng: random.Random) -> dict[str, object]:
  item: dict[str, object] = {}
  for key in ("vat_rate", "reverse_charge_rate"):
    pick = rng.randrange(4)
    if pick == 1:
      item[key] = None
    elif pick >= 2:
      item[key] = rng.choice((0, -0.25, 0.25, 0.12, 0.06, 0.2, 1, 25))
  return item


def _voucher_text(rng: random.Random) -> object:
  kind = rng.randrange(10)
  if kind == 0:
    return rng.choice((None, 7, "", " ", "A", "1", "AA1", "A1B", "Ä1", "A 1", "A-1", "A--1", "A  1", "A_1", "A٣"))
  if kind == 1:
    return rng.choice("ABKZ") + "9" * rng.choice((15, 16, 17, 20, 25, 308, 309, 400, 5000))
  if kind == 2:
    return rng.choice("ab") + rng.choice(("0", "00", "007", "0000"))
  if kind == 3:
    return rng.choice(("  ", "\t", "\n", "\u00a0", "\ufeff")) + rng.choice("AaKz") + str(rng.randint(1, 999)) + rng.choice(("", " ", "\n"))
  sep = rng.choice(("", "", " ", "-"))
  return rng.choice("ABCDEFGHIJKLMabz") + sep + str(rng.choice((rng.randint(1, 999), rng.randint(1, 10**9), 2**53 + 1, 12345678901234567)))


def _resolve_settings(rng: random.Random) -> object:
  kind = rng.randrange(5)
  if kind == 0:
    return None
  if kind == 1:
    return {"default_voucher_series_per_source_type": rng.choice((None, _series_map(rng) or {}))}
  if kind == 2:
    return {"default_voucher_series_per_source_type": _series_map(rng), "default_voucher_series": "Q"}
  if kind == 3:
    return _series_map(rng) or {}
  m = dict(STANDARD)
  m[rng.choice(list(STANDARD))] = rng.choice(("a", "", "AB", " A", "A\n", 5, None, "Z", "Ö"))
  return {"default_voucher_series_per_source_type": m} if rng.random() < 0.5 else m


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

  # The rest of vat-entries.ts. The fiktiv/basis/input generators are recorded straight from the module.
  record("getVatRate", [[t] for t in TREATMENTS + ACCOUNT_TREATMENTS + ODD_TREATMENTS], "api09_get_vat_rate.expected.json.gz", VAT_ENTRIES)
  record("resolveReverseChargeRate", [[_rc_item(rng)] for _ in range(200)], "api09_resolve_reverse_charge_rate.expected.json.gz", VAT_ENTRIES)
  record(
    "reverseChargeKindForSupplierType",
    [[t] for t in [*SUPPLIER_TYPES, "", None, "EU_BUSINESS", "private"]],
    "api09_reverse_charge_kind_for_supplier_type.expected.json.gz",
    VAT_ENTRIES,
  )
  # The no-row branch (the 44xx/45xx range) apart from the chart-row branch, which waits for the vat module's stubs.
  record("costAccountReportsRcBasis", [[a] for a in ACCOUNTS], "api09_cost_account_reports_rc_basis.expected.json.gz", VAT_ENTRIES)
  record(
    "costAccountReportsRcBasis",
    [[a, t] for a in ACCOUNTS for t in [*ACCOUNT_TREATMENTS, None, "", "reverse_charge", "STANDARD_25"]],
    "api09_cost_account_reports_rc_basis_row.expected.json.gz",
    VAT_ENTRIES,
  )
  record(
    "generateSalesVatLines",
    [[_sales_config(rng)] for _ in range(400)],
    "api09_sales_vat_lines.expected.json.gz",
    VAT_ENTRIES,
  )
  purchases = []
  for _ in range(400):
    purchase: dict[str, object] = {"base": _amount(rng), "kind": rng.choice(KINDS)}
    if rng.random() < 0.7:
      purchase["rate"] = rng.choice((*RATES, None))
    if rng.random() < 0.4:
      purchase["basisBase"] = rng.choice((0, None, _amount(rng)))
    purchases.append([purchase])
  record("generateReverseChargePurchaseLines", purchases, "api09_rc_purchase_lines.expected.json.gz", VAT_ENTRIES)
  record(
    "generateReverseChargeBasisLines",
    # The undefined-rate calls (the TS `vatRate = 0.25` default) are appended without drawing from the rng, so the
    # files recorded after this one keep their inputs.
    [[_amount(rng), _rate(rng), rng.choice(SUPPLIER_TYPES)] for _ in range(300)]
    + [[base, UNDEFINED, t] for base in (1000, 0, 123.45, -500.5, 0.01) for t in SUPPLIER_TYPES],
    "api09_rc_basis_lines.expected.json.gz",
    VAT_ENTRIES,
  )
  record(
    "generateInputVatLine",
    [[_amount(rng)] if rng.random() < 0.2 else [_amount(rng), _rate(rng)] for _ in range(400)],
    "api09_input_vat_line.expected.json.gz",
    VAT_ENTRIES,
  )
  extract = [[_amount(rng), _rate(rng)] for _ in range(500)]
  record("extractNetAmount", extract, "api09_extract_net_amount.expected.json.gz", VAT_ENTRIES)
  record("extractVatAmount", extract, "api09_extract_vat_amount.expected.json.gz", VAT_ENTRIES)

  # The account-set predicates over every account of 2600-2669 and 4400-4619, plus the odd spellings.
  corpus = [[a] for a in [*map(str, range(2600, 2670)), *map(str, range(4400, 4620)), *ACCOUNTS]]
  for export, out in (
    ("isReverseChargeBasisAccount", "api09_is_rc_basis_account"),
    ("isReverseChargeBasisLeg", "api09_is_rc_basis_leg"),
    ("isReverseChargeVatAccount", "api09_is_rc_vat_account"),
    ("isGeneratedVatAccount", "api09_is_generated_vat_account"),
  ):
    record(export, corpus, f"{out}.expected.json.gz", VAT_ENTRIES)

  # The rest of vat-registration.ts.
  registrations = [True, False, None, 0, 1, "false", ""]
  record("isNotVatRegistered", [[r] for r in registrations], "api09_is_not_vat_registered.expected.json.gz", VAT_REGISTRATION)
  record(
    "vatTreatmentForRegistration",
    [[t, r] for t in [*TREATMENTS, *ACCOUNT_TREATMENTS, *ODD_TREATMENTS] for r in registrations],
    "api09_vat_treatment_for_registration.expected.json.gz",
    VAT_REGISTRATION,
  )

  # The rest of voucher-series-resolver.ts.
  record("parseVoucher", [[_voucher_text(rng)] for _ in range(600)], "api09_parse_voucher.expected.json.gz", RESOLVER)
  record(
    "resolveDefaultSeriesForSource",
    [[_resolve_settings(rng), rng.choice([*STANDARD, "future_type", "constructor", "toString"])] for _ in range(400)],
    "api09_resolve_default_series.expected.json.gz",
    RESOLVER,
  )


if __name__ == "__main__":
  main()
