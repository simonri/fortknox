"""Record the dimension and currency-helper parity fixtures from Accounted (ledger.api.08, PLAN §6.2).

  docs/port/tools/parity/setup.sh                                # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_ledger_dimensions.py

| Fixture (under ledger/)                          | TS                                                                  | Python                                             |
| ------------------------------------------------ | ------------------------------------------------------------------- | -------------------------------------------------- |
| normalize_line_dimensions.expected.json.gz       | src/lib/bookkeeping/dimension-resolver.ts#normalizeLineDimensions   | api.dimensions.resolver.normalize_line_dimensions  |
| coerce_dimensions_bag.expected.json.gz           | src/lib/bookkeeping/dimension-resolver.ts#coerceDimensionsBag       | api.dimensions.resolver.coerce_dimensions_bag      |
| merge_dimension_bags.expected.json.gz            | src/lib/bookkeeping/dimension-resolver.ts#mergeDimensionBags        | api.dimensions.resolver.merge_dimension_bags       |
| dimensions_bag_key.expected.json.gz              | src/lib/bookkeeping/dimension-resolver.ts#dimensionsBagKey          | api.dimensions.resolver.dimensions_bag_key         |
| dimension_bag_key.expected.json.gz               | src/lib/bookkeeping/dimension-carry.ts#dimensionBagKey              | api.dimensions.carry.dimension_bag_key             |
| carries_object_balances.expected.json.gz         | src/lib/bookkeeping/dimension-carry.ts#carriesObjectBalances        | api.dimensions.carry.carries_object_balances       |
| split_balance_lines.expected.json.gz             | src/lib/bookkeeping/dimension-carry.ts#splitBalanceLines            | api.dimensions.carry.split_balance_lines           |
| format_dimension_validation_issues.expected.json.gz | src/lib/bookkeeping/dimension-errors.ts#formatDimensionValidationIssues | api.dimensions.errors.format_dimension_validation_issues |
| format_mandatory_dimension_violation.expected.json.gz | src/lib/bookkeeping/dimension-errors.ts#formatMandatoryDimensionViolation | api.dimensions.errors.format_mandatory_dimension_violation |
| dimension_validation_error.expected.json.gz      | dimensions_oracle.ts#dimensionValidationErrorOf                     | api.dimensions.errors.DimensionValidationError     |
| mandatory_dimension_missing_error.expected.json.gz | dimensions_oracle.ts#mandatoryDimensionMissingErrorOf             | api.dimensions.errors.MandatoryDimensionMissingError |
| apply_dimension_rules.expected.json.gz           | src/lib/bookkeeping/dimension-rules.ts#applyDimensionRules          | api.dimensions.rules.apply_dimension_rules         |
| assert_mandatory_dimensions.expected.json.gz     | dimensions_oracle.ts#assertMandatoryDimensionsOutcome               | api.dimensions.rules.assert_mandatory_dimensions   |
| resolve_sek_amount_or_null.expected.json.gz      | src/lib/bookkeeping/currency-utils.ts#resolveSekAmountOrNull        | api.currency.currency_utils.resolve_sek_amount_or_null |
| resolve_sek_amount.expected.json.gz              | src/lib/bookkeeping/currency-utils.ts#resolveSekAmount              | api.currency.currency_utils.resolve_sek_amount     |
| build_currency_metadata.expected.json.gz         | src/lib/bookkeeping/currency-utils.ts#buildCurrencyMetadata         | api.currency.currency_utils.build_currency_metadata |
| sek_of_foreign.expected.json.gz                  | src/lib/bookkeeping/currency-utils.ts#sekOfForeign                  | api.currency.currency_utils.sek_of_foreign         |
| is_kronor_currency.expected.json.gz              | src/lib/bookkeeping/currency-utils.ts#isKronorCurrency              | api.currency.currency_utils.is_kronor_currency     |
| is_ledger_currency.expected.json.gz              | src/lib/bookkeeping/currency-utils.ts#isLedgerCurrency              | api.currency.currency_utils.is_ledger_currency     |
| supplier_invoice_sek_amounts.expected.json.gz    | src/lib/currency/supplier-invoice-rate.ts#supplierInvoiceSekAmounts | api.currency.supplier_invoice_rate.supplier_invoice_sek_amounts |

Inputs are seeded random: bags over a key pool with leading zeros, zero, non-numeric, huge and array-index-boundary
keys and a value pool with blanks, padding, the SIE framing characters, 40/41-character codes and non-strings;
money-shaped doubles with half-öre ties, negatives and zeros of both signs.

Deterministic: a re-record against the same Accounted commit reproduces every file byte for byte.
"""

# ruff: noqa: E501 (the fixture table is kept whole)

import json
import os
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
RUN = HERE / "run.mjs"
LEDGER = ROOT / "services/api/src/api/tests/parity/ledger"
ORACLE = "parity:dimensions_oracle.ts"
RESOLVER = "src/lib/bookkeeping/dimension-resolver.ts"
CARRY = "src/lib/bookkeeping/dimension-carry.ts"
ERRORS = "src/lib/bookkeeping/dimension-errors.ts"
RULES = "src/lib/bookkeeping/dimension-rules.ts"
CURRENCY_UTILS = "src/lib/bookkeeping/currency-utils.ts"
SUPPLIER_RATE = "src/lib/currency/supplier-invoice-rate.ts"

UNDEFINED = {"$undefined": True}
NEG_ZERO = {"$num": "-0"}

KEYS = ["1", "6", "01", "06", "0", "00", "7", "21", "10", "2", "9", "20", "projekt", "-1", "1.5", " 1", "1 ", "007", "1e2"]
KEYS += ["99999999999999999999", "4294967295", "4294967294", "abc", "", "x", "٣", "１", "2147483648", "100"]
VALUES: list[object] = ["P001", " P1 ", "", "  ", "KS01", "\tKS\n", "x" * 40, "x" * 41, 'P"1', "P{1}", "P}", "Å", "P1\n"]
VALUES += [42, None, True, " P ", "​P", "﻿KS", "KB-GAMMAL", "100", "P001"]
ALIASES: list[object] = ["KS01", "  KS02 ", "", "   ", None, "　P　", "P-ALIAS"]


def run(module: str, export: str, cases: list[list[object]], out: Path, tmp: Path) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(out)], check=True, env=dict(os.environ))


def bag(rng: random.Random, size: int | None = None) -> dict[str, object]:
  n = rng.randint(0, 4) if size is None else size
  return {rng.choice(KEYS): rng.choice(VALUES) for _ in range(n)}


def clean_bag(rng: random.Random) -> dict[str, str]:
  """A bag of canonical keys and plain codes (what the producers hand over after normalization)."""
  return {rng.choice(["1", "6", "7", "10", "21", "2", "100"]): rng.choice(["P001", "KS01", "B", "x" * 40, "Å"]) for _ in range(rng.randint(0, 4))}


def line(rng: random.Random, account: str | None = None) -> dict[str, object]:
  out: dict[str, object] = {}
  if account is not None:
    out["account_number"] = account
  roll = rng.random()
  if roll < 0.7:
    out["dimensions"] = bag(rng)
  elif roll < 0.8:
    out["dimensions"] = None
  if rng.random() < 0.4:
    out["cost_center"] = rng.choice(ALIASES)
  if rng.random() < 0.4:
    out["project"] = rng.choice(ALIASES)
  return out


def amount(rng: random.Random) -> object:
  roll = rng.random()
  if roll < 0.05:
    return 0
  if roll < 0.08:
    return NEG_ZERO
  if roll < 0.2:
    return rng.choice([0.005, 0.015, 1.005, 2.675, 10.075, -1.005, -0.005, 0.004, -0.004, 1e-9, 1234567.895])
  value = round(rng.uniform(-50000, 50000), rng.choice([0, 1, 2, 3, 4]))
  return value


def record_resolver(rng: random.Random, t: Path) -> None:
  lines = [[line(rng)] for _ in range(3000)]
  lines += [[{}], [{"cost_center": None, "project": None}], [{"dimensions": {"01": "", "1": "X"}}], [{"dimensions": {"1": "", "01": "X"}, "cost_center": "A"}]]
  run(RESOLVER, "normalizeLineDimensions", lines, LEDGER / "normalize_line_dimensions.expected.json.gz", t)

  raws: list[object] = [bag(rng) for _ in range(2500)]
  raws += [UNDEFINED, None, "P001", ["6", "P001"], 42, True, {}, {"6": "x" * 40}, {"6": "x" * 41}, {"6": {"nested": 1}}, {"6": ["P"]}]
  run(RESOLVER, "coerceDimensionsBag", [[r] for r in raws], LEDGER / "coerce_dimensions_bag.expected.json.gz", t)

  def maybe_bag() -> object:
    roll = rng.random()
    return UNDEFINED if roll < 0.1 else None if roll < 0.2 else bag(rng)

  run(RESOLVER, "mergeDimensionBags", [[maybe_bag(), maybe_bag()] for _ in range(2500)], LEDGER / "merge_dimension_bags.expected.json.gz", t)

  # Long bags of mixed keys: Number() is NaN for some, so the numeric sort's comparator is inconsistent and the order
  # is V8's algorithm (binary insertion up to 7 keys, TimSort's first run beyond).
  key_bags: list[object] = [clean_bag(rng) for _ in range(1500)] + [bag(rng) for _ in range(500)] + [bag(rng, rng.randint(5, 40)) for _ in range(800)]
  key_bags += [UNDEFINED, {}]
  run(RESOLVER, "dimensionsBagKey", [[b] for b in key_bags], LEDGER / "dimensions_bag_key.expected.json.gz", t)
  run(CARRY, "dimensionBagKey", [[b] for b in key_bags if b is not UNDEFINED], LEDGER / "dimension_bag_key.expected.json.gz", t)


def record_carry(rng: random.Random, t: Path) -> None:
  accounts = ["2610", "2611", "2640", "2650", "26", "2", "", "1510", "2440", "1930", "3001", "0260", "26xx", " 2610"]
  run(CARRY, "carriesObjectBalances", [[a] for a in accounts], LEDGER / "carries_object_balances.expected.json.gz", t)

  cases: list[list[object]] = []
  for _ in range(2500):
    roll = rng.random()
    parts: object
    if roll < 0.1:
      parts = UNDEFINED
    elif roll < 0.15:
      parts = []
    else:
      parts = []
      for _ in range(rng.randint(1, 4)):
        part: dict[str, object] = {"amount": amount(rng)}
        if rng.random() < 0.9:
          part["dimensions"] = clean_bag(rng)
        parts.append(part)
    cases.append([rng.choice(["1510", "1630", "2440"]), amount(rng), parts, rng.choice(["Ingående balans", "IB 2026", ""])])
  run(CARRY, "splitBalanceLines", cases, LEDGER / "split_balance_lines.expected.json.gz", t)


def issue(rng: random.Random) -> object:
  roll = rng.random()
  reason = rng.choice(["unknown_dimension", "unknown_value", "archived_value", "archived_dimension"])
  out: dict[str, object] = {"sie_dim_no": rng.choice(["1", "6", "21", "9"]), "code": rng.choice(["P001", "KB7", None, "", 'A"B']), "reason": reason}
  if rng.random() < 0.6:
    out["dimension_name"] = rng.choice(["Projekt", "Kostnadsställe", "Kostnadsbärare", ""])
  if roll < 0.08:
    out["reason"] = rng.choice(["bogus", None, 1])
  elif roll < 0.12:
    out["sie_dim_no"] = rng.choice([6, None])
  elif roll < 0.15:
    out["dimension_name"] = rng.choice([1, None])
  elif roll < 0.17:
    return rng.choice([None, "x", 1, ["6"]])
  return out


def record_errors(rng: random.Random, t: Path) -> None:
  raws: list[object] = [[issue(rng) for _ in range(rng.randint(0, 4))] for _ in range(2000)]
  raws += [UNDEFINED, None, "issues", {}, {"0": {"sie_dim_no": "6", "code": "X", "reason": "unknown_value"}}, 1]
  run(ERRORS, "formatDimensionValidationIssues", [[r] for r in raws], LEDGER / "format_dimension_validation_issues.expected.json.gz", t)

  well_formed = [
    [
      i
      for i in (issue(rng) for _ in range(rng.randint(0, 4)))
      if isinstance(i, dict) and i.get("reason") in ("unknown_dimension", "unknown_value", "archived_value", "archived_dimension")
    ]
    for _ in range(500)
  ]
  run(ORACLE, "dimensionValidationErrorOf", [[w] for w in well_formed], LEDGER / "dimension_validation_error.expected.json.gz", t)

  def violation() -> dict[str, object]:
    return {
      "account_number": rng.choice(["4010", "5010", "7510"]),
      "sie_dim_no": rng.choice(["1", "6", "21"]),
      "dimension_name": rng.choice(["Projekt", "Kostnadsställe", ""]),
    }

  run(ERRORS, "formatMandatoryDimensionViolation", [[violation()] for _ in range(200)], LEDGER / "format_mandatory_dimension_violation.expected.json.gz", t)
  run(
    ORACLE,
    "mandatoryDimensionMissingErrorOf",
    [[[violation() for _ in range(rng.randint(0, 3))]] for _ in range(300)],
    LEDGER / "mandatory_dimension_missing_error.expected.json.gz",
    t,
  )


def rule(rng: random.Random) -> dict[str, object]:
  rule_type = rng.choice(["required", "default", "fixed"])
  dim = rng.choice([("6", "Projekt"), ("1", "Kostnadsställe"), ("21", "Kostnadsbärare")])
  code: object = None if rule_type == "required" else rng.choice(["P001", "KS01", "PLOCK", "", None])
  return {"account_number": rng.choice(["4010", "5010", "1930"]), "rule_type": rule_type, "sie_dim_no": dim[0], "dimension_name": dim[1], "value_code": code}


def record_rules(rng: random.Random, t: Path) -> None:
  cases = []
  for _ in range(2500):
    lines = [line(rng, rng.choice(["4010", "5010", "1930", "3001"])) for _ in range(rng.randint(0, 4))]
    cases.append([lines, [rule(rng) for _ in range(rng.randint(0, 4))]])
  run(RULES, "applyDimensionRules", cases, LEDGER / "apply_dimension_rules.expected.json.gz", t)
  run(ORACLE, "assertMandatoryDimensionsOutcome", cases, LEDGER / "assert_mandatory_dimensions.expected.json.gz", t)


def record_currency_utils(rng: random.Random, t: Path) -> None:
  currencies: list[object] = ["SEK", "EUR", "USD", "", None, UNDEFINED, "sek", "NOK"]
  rates: list[object] = [None, UNDEFINED, 0, -11.5, 11.5, 10.4567, 0.0721, 1, NEG_ZERO, 13.3333]
  cases = []
  for _ in range(4000):
    amount_sek = rng.choice([None, UNDEFINED, amount(rng), amount(rng)])
    cases.append([amount(rng), amount_sek, rng.choice(currencies), rng.choice(rates)])
  cases += [[100.33, None, "EUR", 11.5], [100, 1150.456, "EUR", 11.5], [1.005, None, "EUR", 1], [0.1, None, "USD", 10.05]]
  run(CURRENCY_UTILS, "resolveSekAmountOrNull", cases, LEDGER / "resolve_sek_amount_or_null.expected.json.gz", t)
  run(CURRENCY_UTILS, "resolveSekAmount", cases, LEDGER / "resolve_sek_amount.expected.json.gz", t)
  meta = [[rng.choice(currencies), rng.choice([None, UNDEFINED, 0, amount(rng)]), rng.choice(rates)] for _ in range(1000)]
  run(CURRENCY_UTILS, "buildCurrencyMetadata", meta, LEDGER / "build_currency_metadata.expected.json.gz", t)
  # f55bc8614's helpers, on their own seed so the cases above stay as recorded.
  heads = random.Random(813)
  products = [[amount(heads), heads.choice([11.5, 10.4567, 0.0721, 1, 13.3333, 10.9455, 11.1465, 3])] for _ in range(3000)]
  products += [[30, 10.9455], [33.33, 11.5], [-56650, 11.1465], [-1.005, 1], [1.005, 1], [10.075, 1], [-0.001, 1], [0, 11.42]]
  run(CURRENCY_UTILS, "sekOfForeign", products, LEDGER / "sek_of_foreign.expected.json.gz", t)
  codes = [[c] for c in currencies + ["Sek", "eur", " SEK"]]
  run(CURRENCY_UTILS, "isKronorCurrency", codes, LEDGER / "is_kronor_currency.expected.json.gz", t)
  run(CURRENCY_UTILS, "isLedgerCurrency", codes, LEDGER / "is_ledger_currency.expected.json.gz", t)

  sek_cases = []
  for _ in range(3000):
    rate_value = rng.choice([1, 11.5, 10.05, rng.uniform(0.01, 20), round(rng.uniform(0.01, 20), 4), 99999.9999])
    resolved = {"currency": "EUR", "rate": rate_value, "exchangeRate": rate_value, "exchangeRateDate": None, "source": "supplied"}
    sek_cases.append([resolved, {"subtotal": amount(rng), "vatAmount": amount(rng), "total": amount(rng)}])
  sek_cases.append(
    [
      {"currency": "USD", "rate": 10.05, "exchangeRate": 10.05, "exchangeRateDate": None, "source": "supplied"},
      {"subtotal": 0.1, "vatAmount": 0.1, "total": 0.2},
    ]
  )
  run(SUPPLIER_RATE, "supplierInvoiceSekAmounts", sek_cases, LEDGER / "supplier_invoice_sek_amounts.expected.json.gz", t)


def main() -> None:
  LEDGER.mkdir(parents=True, exist_ok=True)
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    record_resolver(random.Random(808), t)
    record_carry(random.Random(809), t)
    record_errors(random.Random(810), t)
    record_rules(random.Random(811), t)
    record_currency_utils(random.Random(812), t)


if __name__ == "__main__":
  main()
