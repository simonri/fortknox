/**
 * Web stub of Accounted's src/lib/reports/vat-declaration.ts (reports.api.08), in part, with the TS bodies: the
 * account lists lib/vat/partly-settled-rest.ts reads, and the totals the checks take from a declaration over HTTP. The reports module owns the file.
 */
import type { VatCheckAccountTotals } from "@/lib/reports/vat-declaration-checks";
import { VAT_ACCOUNT_TABLE } from "@/lib/vat/moms-box-mapping";
import type { VatDeclaration } from "@/types";

/** The fixed BAS accounts that define a momsdeklaration line. */
export const VAT_ACCOUNTS: readonly string[] = Object.entries(VAT_ACCOUNT_TABLE)
  .filter(([, row]) => row.declared !== false)
  .map(([account]) => account);

/** The accounts a momsredovisning nets to: 2650 and 1650. */
export const VAT_SETTLEMENT_NET_ACCOUNTS: readonly string[] = ["2650", "1650"];

const DECLARED_VAT_ROWS = Object.entries(VAT_ACCOUNT_TABLE).filter(
  ([, row]) => row.declared !== false,
);

/** Output VAT accounts (26xx, credit side): the declared rows of ACCOUNT_RUTA in the TS. */
export const VAT_OUTPUT_ACCOUNTS: readonly string[] = DECLARED_VAT_ROWS.filter(
  ([account, row]) => account.startsWith("26") && row.side === "credit",
).map(([account]) => account);

/** Input VAT accounts feeding ruta 48 (2640-2649 series). */
export const VAT_INPUT_ACCOUNTS: readonly string[] = DECLARED_VAT_ROWS.filter(
  ([, row]) => row.box === "48",
).map(([account]) => account);

/**
 * Rebuild the per-account totals map `runVatDeclarationChecks` takes as its
 * optional second argument, from a declaration that may have arrived as JSON
 * over HTTP.
 *
 * Returns undefined when the pair is absent, which makes the check fall back to
 * its weaker ruta 48 comparison. That is deliberate: an empty map would read as
 * "0 kr beräknad ingående moms" and turn a correct declaration into a warning.
 */
export function rcInputTotalsFromDeclaration(
  declaration: Pick<VatDeclaration, "rcInputAccountTotals">,
): VatCheckAccountTotals | undefined {
  const pair = declaration.rcInputAccountTotals;
  return pair ? new Map(Object.entries(pair)) : undefined;
}
