/**
 * Oracle for purchasing.api.09: lib/supplier-invoices/duplicate-sentences.ts through next-intl's createTranslator over the
 * real messages, as reference-reuse-notice.ts calls it. Recorded by docs/port/tools/parity/record_purchasing_api09.py.
 */

import { createRequire } from "node:module";
import type { SupplierInvoiceReferenceReuse } from "@/lib/supplier-invoices/duplicate-lookup";
import {
  reusedReferenceText,
  type SupplierInvoiceEditorTranslator,
} from "@/lib/supplier-invoices/duplicate-sentences";
import en from "@/messages/en.json";
import sv from "@/messages/sv.json";

// next-intl is the copy's own dependency; this file lives outside the copy, whose directory is the cwd.
const { createTranslator } = createRequire(`${process.cwd()}/package.json`)(
  "next-intl",
) as {
  createTranslator: (options: {
    locale: string;
    messages: unknown;
    namespace: string;
  }) => unknown;
};

export function referenceText(
  locale: "sv" | "en",
  reuse: SupplierInvoiceReferenceReuse,
): string {
  const t = createTranslator({
    locale,
    messages: { sv, en }[locale],
    namespace: "supplier_invoice_editor",
  }) as SupplierInvoiceEditorTranslator;
  return reusedReferenceText(t, reuse);
}
