import { PortStub } from "@/lib/port-stub";
import type { CompanySettings } from "@/types";

/**
 * Stub of Accounted's src/lib/invoices/invoice-type-toggles.ts (invoicing.api.06), which InvoiceTypesSettings
 * (tenancy.web.01) reads. INVOICE_TYPE_TOGGLES is an owner-value stub (RULINGS ruling 1), copied verbatim and pinned
 * by apps/web/src/lib/settings/owner-value-stubs.test.ts; isInvoiceTypeEnabled throws until invoicing ports it. Row:
 * docs/port/manifest/stubs/tenancy.csv.
 */

export const INVOICE_TYPE_TOGGLES = [
  "quotes_enabled",
  "proforma_enabled",
  "recurring_invoices_enabled",
  "self_billing_enabled",
] as const;

export type InvoiceTypeToggle = (typeof INVOICE_TYPE_TOGGLES)[number];

export type InvoiceTypeFlags =
  | Partial<Pick<CompanySettings, InvoiceTypeToggle>>
  | null
  | undefined;

export function isInvoiceTypeEnabled(
  _settings: InvoiceTypeFlags,
  _toggle: InvoiceTypeToggle,
): boolean {
  throw new PortStub(
    "src/lib/invoices/invoice-type-toggles.ts:isInvoiceTypeEnabled",
  );
}
