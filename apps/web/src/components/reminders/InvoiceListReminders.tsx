import { useCallback, useState } from "react";
import { markPortStub } from "@/lib/port-stub";
import type { ReminderOverview } from "@/lib/reminders/overview";

/**
 * Stub of Accounted's src/components/reminders/InvoiceListReminders.tsx (invoicing.web.10): the invoice list's way to
 * reminders, the offer to turn them on or the quiet status control. The hook answers what Accounted's answers while
 * REMINDERS_SENDING_ENABLED is off, which it is: no entry, no offer, no read.
 */
export function useInvoiceListReminders(_active: boolean): {
  entry: "offer" | "status" | null;
  offerShown: boolean;
  offerCount: number;
  dismiss: () => void;
  openSheet: () => void;
  sheet: {
    open: boolean;
    onOpenChange: (open: boolean) => void;
    onChanged: (overview: ReminderOverview) => void;
  };
} {
  markPortStub(
    "src/components/reminders/InvoiceListReminders.tsx:useInvoiceListReminders",
  );
  const [open, setOpen] = useState(false);
  const nothing = useCallback(() => {}, []);
  return {
    entry: null,
    offerShown: false,
    offerCount: 0,
    dismiss: nothing,
    openSheet: () => setOpen(true),
    sheet: { open, onOpenChange: setOpen, onChanged: nothing },
  };
}

export function RemindersOfferRow(_props: {
  count: number;
  onOpen: () => void;
  onDismiss: () => void;
}) {
  markPortStub(
    "src/components/reminders/InvoiceListReminders.tsx:RemindersOfferRow",
  );
  return null;
}
