/**
 * Owner-module values of Accounted's src/lib/modules/manifest.ts (tenancy.api.07), copied as typed stub values
 * (RULINGS 1) because the menu's gate types (components/dashboard/nav-v2.ts, lib/navigation/nav-gates.ts) name a
 * module before tenancy ports the manifest. Pinned by lib/modules/manifest.test.ts.
 */
export const MODULE_IDS = [
  "platform",
  "ledger",
  "transactions",
  "bank-feed",
  "invoicing",
  "supplier-invoices",
  "payments",
  "payroll",
  "expenses",
  "vat",
  "assets",
  "year-end",
  "inbox",
  "collections",
  "pos",
  "webshop",
  "skatteverket",
  "deadlines",
  "import",
  "parties",
  "corporate",
  "capital",
  "formation",
  "agent",
  "byra",
] as const;

export type ModuleId = (typeof MODULE_IDS)[number];
