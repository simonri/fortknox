import { describe, expect, it } from "vitest";
import { DIALOG_WIDTH } from "@/components/ui/dialog-width";
import {
  ROW_CHECKBOX_HIT_AREA_CLASS,
  TOTAL_TD_CLASS,
} from "@/components/ui/dry-table-classes";
import { MENU_SEPARATOR_CLASS } from "@/components/ui/field-classes";
import { VOUCHER_WARNING_CODES } from "@/lib/bookkeeping/voucher-plausibility";
import { CARD_LEDGER_PATTERN } from "@/lib/cash-accounts/card-ledger";
import { INBOX_UPLOAD_ACCEPT } from "@/lib/documents/inbox-upload-accept";
import { EXPENSE_CLAIM_REVERSE_CHARGE_KINDS } from "@/lib/expenses/expense-claim-vat";

/**
 * Pins the owner-value stubs integrations_core.delta.03 added (stubs/integrations_core.csv) to the values Accounted
 * spells at the pin (RULINGS ruling 1): src/components/ui/dialog.tsx DIALOG_WIDTH, dry-table.tsx TOTAL_TD_CLASS and
 * ROW_CHECKBOX_HIT_AREA_CLASS, field-classes.ts MENU_SEPARATOR_CLASS, lib/bookkeeping/voucher-plausibility.ts
 * VOUCHER_WARNING_CODES, lib/cash-accounts/card-ledger.ts CARD_LEDGER_PATTERN, lib/documents/upload-types.ts
 * INBOX_UPLOAD_ACCEPT (pickerAccept of INBOX_UPLOAD_TYPES, HEIC and HEIF hidden) and
 * lib/expenses/expense-claim-vat.ts EXPENSE_CLAIM_REVERSE_CHARGE_KINDS. Each owner keeps the value when it lands.
 */
describe("owner-value stubs of integrations_core.delta.03", () => {
  it("DIALOG_WIDTH is the head dialog widths", () => {
    expect(DIALOG_WIDTH).toEqual({
      confirm: "sm:max-w-[440px]",
      form: "sm:max-w-[560px]",
      wide: "sm:max-w-[720px]",
      document: "sm:max-w-[min(1120px,calc(100vw-4rem))]",
    });
  });

  it("the dry-table and menu classes are the head classes", () => {
    expect(TOTAL_TD_CLASS).toBe(
      "h-9 py-2 pr-4 border-t-total font-medium text-strong tabular-nums",
    );
    expect(ROW_CHECKBOX_HIT_AREA_CLASS).toBe(
      "relative after:absolute after:-inset-2 pointer-coarse:after:-inset-3",
    );
    expect(MENU_SEPARATOR_CLASS).toBe("-mx-1 my-1 h-[0.5px] bg-line");
  });

  it("VOUCHER_WARNING_CODES lists the head codes in order", () => {
    expect(VOUCHER_WARNING_CODES).toEqual([
      "INPUT_VAT_ABOVE_RATE",
      "OUTPUT_VAT_ABOVE_RATE",
      "INPUT_VAT_ON_OUTPUT_ACCOUNT",
      "REVERSE_CHARGE_ONE_SIDED",
      "REVENUE_DEBITED_IN_PURCHASE",
      "POSSIBLE_DUPLICATE_VOUCHER",
      "BANK_MOVEMENT_ALREADY_BOOKED",
      "VAT_PERIOD_ALREADY_FILED",
      "VAT_OF_MOVED_CORRECTION",
      "OPEN_INVOICE_COVERS_POSTING",
      "REVERSE_CHARGE_BASIS_TWICE",
    ]);
  });

  it("CARD_LEDGER_PATTERN mirrors the cash_accounts_card_shape CHECK", () => {
    expect(CARD_LEDGER_PATTERN.source).toBe("^(248\\d|289[0469])$");
  });

  it("INBOX_UPLOAD_ACCEPT offers PDFs and photos, HEIC left to iOS to transcode", () => {
    expect(INBOX_UPLOAD_ACCEPT).toBe(".pdf,.jpg,.jpeg,.png,.webp");
  });

  it("EXPENSE_CLAIM_REVERSE_CHARGE_KINDS is the two services kinds", () => {
    expect(EXPENSE_CLAIM_REVERSE_CHARGE_KINDS).toEqual([
      "eu_services",
      "non_eu_services",
    ]);
  });
});
