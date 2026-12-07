"use client";

import { markPortStub } from "@/lib/port-stub";
import type { CompanySettings } from "@/types";

/**
 * Non-throwing stub of src/components/invoices/send-order/SendOrderSection.tsx (invoicing.web.10, row in
 * docs/port/manifest/stubs/tenancy.csv): the ways invoices go out and their order on Utskick, saved on drop.
 * Renders nothing until invoicing ports it with its routes.
 */
export function SendOrderSection(_: { settings: CompanySettings }) {
  markPortStub(
    "src/components/invoices/send-order/SendOrderSection.tsx:SendOrderSection",
  );
  return null;
}
