"""The product's modules (src/lib/modules/manifest.ts).

Typed stub (RULINGS 1) of MODULE_IDS only, copied by platform.api.09: its composition tests check every plug-in's owner
against it. tenancy.api.07 ports the manifest into this module and closes the stubs row.
"""

MODULE_IDS: tuple[str, ...] = (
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
)
