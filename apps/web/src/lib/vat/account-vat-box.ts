import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/vat/account-vat-box.ts (vat.api.01), the per-account momsruta of a 26xx VAT account,
 * which AccountVatBoxSelect and EditAccountDialog (bookkeeping.web.03) read. ACCOUNT_VAT_BOX_CODES and the
 * AccountVatBox type are owner values (RULINGS 1), copied as Accounted spells them and pinned by
 * account-vat-box.test.ts; the functions throw until vat lands. Row: docs/port/manifest/stubs/bookkeeping.csv.
 */

/** Boxes a VAT account can feed: output VAT (10-12, 30-32, 60-62) or input VAT (48). */
export const ACCOUNT_VAT_BOX_CODES = [
  "10",
  "11",
  "12",
  "30",
  "31",
  "32",
  "60",
  "61",
  "62",
  "48",
] as const;

export type AccountVatBoxCode = (typeof ACCOUNT_VAT_BOX_CODES)[number];
export type AccountVatBox = AccountVatBoxCode;

export function isVatBoxAccount(_accountNumber: string): boolean {
  throw new PortStub("src/lib/vat/account-vat-box.ts:isVatBoxAccount");
}

export function basVatBox(_accountNumber: string): AccountVatBoxCode | null {
  throw new PortStub("src/lib/vat/account-vat-box.ts:basVatBox");
}

export function vatBoxLabel(_box: AccountVatBox): string {
  throw new PortStub("src/lib/vat/account-vat-box.ts:vatBoxLabel");
}

export function vatBoxDeviationFromName(
  _accountNumber: string,
  _accountName: string,
): AccountVatBoxCode | null {
  throw new PortStub("src/lib/vat/account-vat-box.ts:vatBoxDeviationFromName");
}
