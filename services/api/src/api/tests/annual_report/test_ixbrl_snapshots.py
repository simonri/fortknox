"""Accounted's recorded files of the iXBRL generator: the K3 document of the fixture (__snapshots__/k3-document.golden.xhtml, the brand in
the programvara name apart) and the K2 statements of a balance in every BR range (__snapshots__/k2-br-characterization.json)."""

import json
import re
from collections.abc import Mapping
from dataclasses import asdict, is_dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from api.annual_report.ixbrl.k2_mapper import K2_BR_MAPPINGS, K2_BR_MAPPINGS_EKONOMISK_FORENING, K2LegalForm, map_trial_balances_to_k2
from api.annual_report.statement_rows import build_br_rows, build_rr_rows
from api.annual_report.trial_balance import TrialBalancePair
from api.money import round_ore
from api.tests.annual_report.ixbrl_inputs import generate, make_k3_input

SNAPSHOTS = Path(__file__).parent / "snapshots"


def test_the_whole_k3_document() -> None:
  assert generate(make_k3_input())["xhtml"] == (SNAPSHOTS / "k3-document.golden.xhtml").read_text()


def balance_in_every_br_range(legal_form: K2LegalForm, scale: Decimal) -> TrialBalancePair:
  """One account at the start of every range, with öre amounts so rounding and smoothing are exercised, a credit 1631 and a debit 2641 so
  the sign reclassifications run, and 2099 balancing the sheet to the öre."""

  def row(account: str, balance: Decimal) -> dict[str, Any]:
    zero = Decimal(0)
    return {"account_number": account, "account_name": f"Konto {account}", "closing_debit": max(balance, zero), "closing_credit": max(-balance, zero)}

  mappings = K2_BR_MAPPINGS_EKONOMISK_FORENING if legal_form == "ekonomisk_forening" else K2_BR_MAPPINGS
  ranges = [
    (start, mapping.balance)
    for mapping in mappings
    if mapping.concept != "AretsResultatEgetKapital"
    for start, _ in ((each.start, each.end) for each in mapping.ranges)
  ]
  rows: list[dict[str, Any]] = []
  for index, (account, balance) in enumerate(ranges, 1):
    amount = round_ore((index * 1_000 + (index % 3) * Decimal("0.37")) * scale)
    rows.append(row(account, amount if balance == "debit" else -amount))
  rows += [row("1631", -round_ore(Decimal("1234.56") * scale)), row("2641", round_ore(Decimal("789.12") * scale))]
  result = sum((each["closing_debit"] - each["closing_credit"] for each in rows), Decimal(0))
  return TrialBalancePair(full=[*rows, row("2099", -result)], pre_closing=[*rows, row("3010", -(result + 500)), row("5010", Decimal(500))])


def _plain(value: Any) -> Any:
  """The port's records under the snapshot's camelCase keys."""
  if is_dataclass(value) and not isinstance(value, type):
    return _plain(asdict(value))
  if isinstance(value, Mapping):
    return {re.sub(r"_([a-z])", lambda match: match[1].upper(), key): _plain(each) for key, each in value.items()}
  return [_plain(each) for each in value] if isinstance(value, list | tuple) else value


@pytest.mark.parametrize("legal_form", ["aktiebolag", "ekonomisk_forening"])
def test_a_balance_in_every_k2_br_range(legal_form: K2LegalForm) -> None:
  mapping = map_trial_balances_to_k2(
    balance_in_every_br_range(legal_form, Decimal(1)), balance_in_every_br_range(legal_form, Decimal("0.9")), legal_form=legal_form
  )
  recorded = json.loads((SNAPSHOTS / "k2-br-characterization.json").read_text(), parse_float=Decimal)[legal_form]
  assert _plain({"br": mapping.br, "totals": mapping.totals, "warnings": mapping.warnings, "unmappedAccounts": mapping.unmapped_accounts}) == {
    key: recorded[key] for key in ("br", "totals", "warnings", "unmappedAccounts")
  }
  balance_sheet = build_br_rows(mapping)
  assert {"assets": balance_sheet.assets, "equityLiabilities": balance_sheet.equity_liabilities} == recorded["brRows"]
  assert build_rr_rows(mapping) == recorded["rrRows"]
