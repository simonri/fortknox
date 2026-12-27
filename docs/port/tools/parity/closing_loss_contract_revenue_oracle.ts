/**
 * Oracle for closing.api.15 (part 2): one year of the underskottsregister, and the pågående-arbeten adjustment with its note facts.
 * Recorded by docs/port/tools/parity/record_closing_api15_loss_contract_revenue.py.
 */

import {
  computeLossYear,
  type LossYearInput,
} from "@/lib/bokslut/loss-carryforward/calculator";
import {
  type ContractInput,
  type ContractRevenueMethod,
  computeContractRevenue,
  DEFAULT_CONTRACT_REVENUE_ACCOUNTS,
} from "@/lib/bokslut/pagaende-arbeten/calculator";
import { contractRevenueDisclosures } from "@/lib/bokslut/pagaende-arbeten/disclosures";
import { unregisteredBalances } from "@/lib/bokslut/pagaende-arbeten/posting";

export function lossYear(input: LossYearInput) {
  return computeLossYear(input);
}

export function contractRevenue(
  method: ContractRevenueMethod,
  contracts: ContractInput[],
  balances: Record<string, number>,
  ledger: Record<string, number>,
) {
  const accounts = {
    ...DEFAULT_CONTRACT_REVENUE_ACCOUNTS,
    revenueAdjustment: "3095",
  };
  const result = computeContractRevenue(method, contracts, accounts, balances);
  return {
    result,
    disclosures: contractRevenueDisclosures(result, contracts),
    unregistered: unregisteredBalances(ledger, balances, accounts),
  };
}
