"use client";

import { markPortStub, PortStub } from "@/lib/port-stub";
import type { RecurringInvoiceSchedule } from "@/types";

/**
 * Stub of Accounted's src/components/invoices/NewRecurringScheduleDialog.tsx (invoicing.web.05). The recurring
 * schedules page (invoicing.web.02) mounts it twice on every visit with `open` false, so the closed dialog renders
 * nothing and marks itself; opening it ("Nytt schema", or a row's edit) throws until web.05 ports the dialog. Props
 * copied. Row: docs/port/manifest/stubs/invoicing.csv.
 */
interface Props {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** Fired after a successful create or edit. Hosts close the dialog and refresh their list. */
  onSaved: () => void;
  /** When provided, the dialog edits this schedule (PATCH) instead of creating a new one. */
  schedule?: RecurringInvoiceSchedule;
}

export default function NewRecurringScheduleDialog({ open }: Props) {
  markPortStub(
    "src/components/invoices/NewRecurringScheduleDialog.tsx:default",
  );
  if (open) {
    throw new PortStub(
      "src/components/invoices/NewRecurringScheduleDialog.tsx:default",
    );
  }
  return null;
}
