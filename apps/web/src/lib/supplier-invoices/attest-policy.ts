/**
 * Web copy of byteOrder and sameIdSet from Accounted's src/lib/supplier-invoices/attest-policy.ts at the pin, TS bodies
 * unchanged, for AttestSettingsContent's draft comparison. The rest of that file is the server's attest rules:
 * api.supplier_invoices.attest_policy.
 */

/** Byte order, as Postgres orders uuids and text under COLLATE "C". */
export const byteOrder = (a: string, b: string) => (a < b ? -1 : a > b ? 1 : 0);

/** The same people, in any order. */
export const sameIdSet = (a: readonly string[], b: readonly string[]) =>
  a.length === b.length &&
  [...a].sort(byteOrder).join(",") === [...b].sort(byteOrder).join(",");
