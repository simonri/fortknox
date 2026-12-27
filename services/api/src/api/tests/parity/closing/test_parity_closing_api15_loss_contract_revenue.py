"""Golden parity of a year of the underskottsregister and of the pågående-arbeten adjustment with its note facts (recorded by
docs/port/tools/parity/record_closing_api15_loss_contract_revenue.py)."""

from dataclasses import asdict
from decimal import Decimal
from typing import Any

from api.closing.contract_revenue_calculator import ContractInput, ContractRevenueAccounts, compute_contract_revenue
from api.closing.contract_revenue_disclosures import contract_revenue_disclosures
from api.closing.contract_revenue_posting import unregistered_balances
from api.closing.loss_carryforward_calculator import AmountBlock, GroupBlock, LossYearInput, compute_loss_year
from api.tests.parity.closing.test_parity_closing_api03_assets import _check

type Row = dict[str, Any]


def test_a_year_of_the_register() -> None:
  def computed(year: Row) -> Row:
    amount_block, group_block = year.pop("amount_block"), year.pop("group_block")
    blocks = {
      "amount_block": AmountBlock(**amount_block) if amount_block else None,
      "group_block": GroupBlock(**group_block) if group_block else None,
    }
    return asdict(compute_loss_year(LossYearInput(**year, **blocks)))

  results = _check("loss_year", computed)
  assert {warning for result in results for warning in result["warnings"]} == {
    "amount_block_missing_cost",
    "amount_block_manual_differs",
    "group_block_missing_result",
    "group_block_missing_pool",
    "group_block_manual_differs",
  }
  assert sum(result["amount_block_reduction"] > 0 and result["group_block_reduction"] > 0 for result in results) > 50


def test_the_adjustment_of_pagaende_arbeten() -> None:
  def adjusted(method: Any, contracts: list[Row], balances: Row, ledger: Row) -> Row:
    held = [ContractInput(**contract) for contract in contracts]
    accounts = ContractRevenueAccounts(revenue_adjustment="3095")
    result = compute_contract_revenue(method, held, accounts, balances)
    return {
      "result": asdict(result),
      "disclosures": asdict(contract_revenue_disclosures(result, held)),
      "unregistered": unregistered_balances(ledger, balances, accounts),
    }

  results = _check("contract_revenue", adjusted)
  assert all(sum((line["debit_amount"] - line["credit_amount"] for line in result["result"]["lines"]), Decimal(0)) == 0 for result in results)
  assert {issue["code"] for result in results for issue in result["result"]["issues"]} == {
    "CONTRACT_GRADE_MISSING",
    "CONTRACT_ESTIMATE_BELOW_INCURRED",
    "CONTRACT_LOPANDE_VALUE_MISSING",
  }
