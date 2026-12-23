import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/reminders/SendReminderDialog.tsx (invoicing.web.11): "Skicka påminnelse" on an overdue invoice. It renders nothing until the owner ports it.
 */
interface SendReminderDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  invoiceId: string;
  companyId: string;
  canWrite: boolean;
  onSent: () => void;
}

export function SendReminderDialog(_props: SendReminderDialogProps) {
  markPortStub(
    "src/components/reminders/SendReminderDialog.tsx:SendReminderDialog",
  );
  return null;
}
