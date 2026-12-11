/**
 * Web copy of byteOrder and sameIdSet from Accounted's src/lib/supplier-invoices/attest-policy.ts (purchasing) at the
 * pin, TS bodies unchanged, copied by tenancy.web.09 for AttestSettingsContent's draft comparison; the rest of the
 * file is the server's attest rules and stays with purchasing's port, which keeps or replaces this copy.
 * Row: docs/port/manifest/stubs/tenancy.csv.
 */

/** Byte order, as Postgres orders uuids and text under COLLATE "C". */
export const byteOrder = (a: string, b: string) => (a < b ? -1 : a > b ? 1 : 0);

/** The same people, in any order. */
export const sameIdSet = (a: readonly string[], b: readonly string[]) =>
  a.length === b.length &&
  [...a].sort(byteOrder).join(",") === [...b].sort(byteOrder).join(",");
