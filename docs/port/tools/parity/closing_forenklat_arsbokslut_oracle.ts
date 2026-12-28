/**
 * Oracle for closing.api.12 (part 1): the förenklat årsbokslut's account mapping, layout and statements, and what last
 * year's NE-bilaga hands on. Recorded by docs/port/tools/parity/record_closing_api12_forenklat_arsbokslut.py.
 */
import { carriedInputs } from "@/lib/bokslut/enskild-firma/declaration-inputs";
import {
  isResultAccount,
  isStatementAccount,
  k1ExclusionForAccount,
  k1PostForAccount,
} from "@/lib/bokslut/forenklat-arsbokslut/account-mapping";
import {
  ASSET_POSTS,
  BALANSRAKNING_LAYOUT,
  RESULTATRAKNING_LAYOUT,
} from "@/lib/bokslut/forenklat-arsbokslut/bilaga2";
import { computeForenklatArsbokslut } from "@/lib/bokslut/forenklat-arsbokslut/engine";
import { roundOre } from "@/lib/money";

/* eslint-disable @typescript-eslint/no-explicit-any */
export const layout = () => ({
  resultatrakning: RESULTATRAKNING_LAYOUT,
  balansrakning: BALANSRAKNING_LAYOUT,
  assets: [...ASSET_POSTS].sort(),
});

/** One row per account number: its post by a credit and by a debit balance, its exclusion, and its two class tests. */
export const mapping = (numbers: string[]) =>
  numbers.map((number) => [
    k1PostForAccount(number, -1),
    k1PostForAccount(number, 1),
    k1ExclusionForAccount(number),
    isStatementAccount(number),
    isResultAccount(number),
  ]);

/** Balances are [account, debit, credit] triples: the names follow from the numbers. */
const rows = (balances: any[]) =>
  balances.map(([account_number, closing_debit, closing_credit]) => ({
    account_number,
    account_name: `Konto ${account_number}`,
    closing_debit,
    closing_credit,
  }));

const year = (books: any) =>
  books && { full: rows(books.full), preClosing: rows(books.preClosing) };

export const statements = (input: any) =>
  computeForenklatArsbokslut({
    ...input,
    current: year(input.current),
    previous: year(input.previous),
  } as any);

/** The TS adds R36 and R37 to the expansionsfond in floats; the port adds Decimals, so the float's drift is rounded off here. */
export const carried = (previous: any, preview: any, closingYear: number) => {
  const inputs = carriedInputs(previous, preview, closingYear);
  const fund = inputs.expansionsfondExistingBalance;
  return fund === undefined
    ? inputs
    : { ...inputs, expansionsfondExistingBalance: roundOre(fund) };
};
