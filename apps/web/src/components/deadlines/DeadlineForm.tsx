"use client";

import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/deadlines/DeadlineForm.tsx (tax.web.01), with its props and the
 * DeadlineFormValues type CalendarWorkspace (integrations_core.web.03) hands to the deadline insert. Deadline
 * (src/types) is typed by the form's fields and the ones the calendar toggles, until tax lands the row type.
 */
export type DeadlineType =
  | "delivery"
  | "invoicing"
  | "report"
  | "tax"
  | "other";
export type DeadlinePriority = "critical" | "important" | "normal";

export type Deadline = {
  id: string;
  title: string;
  due_date: string;
  due_time: string | null;
  deadline_type: DeadlineType;
  priority: DeadlinePriority;
  is_completed: boolean;
  completed_at: string | null;
  customer_id: string | null;
  notes: string | null;
} & Record<string, unknown>;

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

export function DeadlineForm(_props: DeadlineFormProps): never {
  throw new PortStub("src/components/deadlines/DeadlineForm.tsx:DeadlineForm");
}
