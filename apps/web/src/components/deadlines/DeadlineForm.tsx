import { markPortStub } from "@/lib/port-stub";
import type { Deadline } from "@/types";

/**
 * Only the fields the form actually manages. Both API routes whitelist to
 * this set; the form must never fabricate values for system fields (source,
 * status, reminder_offsets, tax_*), or editing a system-generated tax
 * deadline would depend on the server whitelist alone to avoid data loss.
 */
export type DeadlineFormValues = Pick<
  Deadline,
  | "title"
  | "due_date"
  | "due_time"
  | "deadline_type"
  | "priority"
  | "customer_id"
  | "notes"
>;

interface DeadlineFormProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onSubmit: (data: DeadlineFormValues) => Promise<void>;
  onDelete?: (deadline: Partial<Deadline>) => void;
  initialData?: Partial<Deadline>;
  initialDate?: Date | null;
  customers: { id: string; name: string }[];
}

/** Stub until part 2 of tax.web.01 ports src/components/deadlines/DeadlineForm.tsx: renders nothing. */
export function DeadlineForm(_props: DeadlineFormProps) {
  markPortStub("src/components/deadlines/DeadlineForm.tsx:DeadlineForm");
  return null;
}
