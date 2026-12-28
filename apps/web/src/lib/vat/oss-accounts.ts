/**
 * What the OSS underlag's "Konton per land" needs of src/lib/vat/oss-accounts.ts (vat.api.02), under EXECUTOR's
 * web-copy rule. The rest of the file is the API's: api.vat.oss_accounts.
 */

export type OssAccountKind = "sales" | "vat";

/** On a VAT account: the account holds the OSS output VAT of every EU country. */
export const OSS_ALL_EU_COUNTRIES = "EU";

/**
 * A VAT rate in percent with at most two decimals, above 0 and below 100.
 * The slack is what binary floating point adds to a two-decimal number
 * (25.55 × 100 is 2554.9999999999995), far below a third decimal: a writer
 * rounds the rate to two decimals before it stores it.
 */
export function isOssVatRate(rate: unknown): rate is number {
  return (
    typeof rate === "number" &&
    Number.isFinite(rate) &&
    rate > 0 &&
    rate < 100 &&
    Math.abs(rate * 100 - Math.round(rate * 100)) < 1e-6
  );
}
