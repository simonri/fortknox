/**
 * Web stub of Accounted's src/lib/reports/vat-declaration.ts (reports.api.08), in part, with the TS bodies: the two
 * account lists lib/vat/partly-settled-rest.ts reads. The reports module owns the file.
 */
import { VAT_ACCOUNT_TABLE } from "@/lib/vat/moms-box-mapping";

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
