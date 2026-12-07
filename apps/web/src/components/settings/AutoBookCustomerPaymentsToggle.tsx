"use client";

import { markPortStub } from "@/lib/port-stub";

/**
 * Non-throwing stub of src/components/settings/AutoBookCustomerPaymentsToggle.tsx (tenancy.web.08, row
 * in docs/port/manifest/stubs/tenancy.csv): the switch for booking a payment that names its customer invoice by OCR on arrival (crm#2226). Renders nothing until
 * the settings PUT takes auto_book_customer_payments (platform.delta.03's UpdateSettingsSchema strips it, so the switch would never save).
 */
export function AutoBookCustomerPaymentsToggle() {
  markPortStub(
    "src/components/settings/AutoBookCustomerPaymentsToggle.tsx:AutoBookCustomerPaymentsToggle",
  );
  return null;
}
