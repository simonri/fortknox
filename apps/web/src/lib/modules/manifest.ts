/**
 * Web copy of MODULE_IDS and ModuleId of Accounted's src/lib/modules/manifest.ts, whose manifest is ported on the
 * server (api.companies.modules.manifest). The menu's gate types (components/dashboard/nav-v2.ts,
 * lib/navigation/nav-gates.ts) name a module. Pinned by lib/modules/manifest.test.ts.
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
