import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";

/**
 * Port of Accounted's src/components/expenses/__tests__/learned-account-prefill.test.ts (PH 101: "jag måste ... välja
 * konto" on every receipt): the utlägg dialog opens with what the company booked the merchant on before. The wiring is
 * pinned on the source, whitespace aside. use-learned-expense-account.ts is still purchasing.web.05's stub, so the
 * hook's case is it.fails until it lands.
 */

const read = (file: string) =>
  readFileSync(resolve(import.meta.dirname, file), "utf8");
const hook = read("use-learned-expense-account.ts");
const dialog = read("../extensions/general/RegisterExpenseDialog.tsx");

describe("the learned cost account in the utlägg dialog", () => {
  it.fails("reads the counterparty template through the owner-paid lookup and rule, and the company's claims (behind_pin purchasing.web.05)", () => {
    expect(hook).toContain("/settings/counterparty-templates?counterparty=");
    expect(hook).toContain("templateCostAccount(");
    expect(hook).toMatch(/readJson\(\s*"\/expense-claims"/);
    expect(hook).toContain("learnedExpenseAccount(");
  });

  it("fills only an empty field a person has not picked, with an account the dialog can book, and a pick or clear stays theirs", () => {
    expect(dialog).toMatch(
      /useLearnedExpenseAccount\(\s*open \? merchant : null,\s*chart,?\s*\)/,
    );
    expect(dialog).toMatch(
      /if \(\s*!open \|\|\s*!learnedAccount \|\|\s*!isCostAccount\(learnedAccount\) \|\|\s*accountPicked\.current \|\|\s*expenseAccount\s*\)\s*return;/,
    );
    expect(dialog).toMatch(
      /accountPicked\.current = true;\s+setExpenseAccount\(account\)/,
    );
    expect(dialog).toMatch(
      /setExpenseAccount\(""\);\s+accountPicked\.current = false/,
    );
  });

  it("says where the proposal came from while the field holds it", () => {
    expect(dialog).toContain('t("expense_account_learned", { merchant })');
  });
});
