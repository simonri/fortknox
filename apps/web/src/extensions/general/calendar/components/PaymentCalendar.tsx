"use client";

import type {
  Deadline,
  DeadlineFormValues,
} from "@/components/deadlines/DeadlineForm";
import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/extensions/general/calendar/components/PaymentCalendar.tsx (tax.web.02), with its props, for
 * the calendar workspace (CalendarWorkspace, integrations_core.web.03). Rendering it throws until tax ports the
 * calendar. Invoice (src/types) is typed loosely: the workspace only passes the rows through.
 */
export type Invoice = { id: string } & Record<string, unknown>;

interface PaymentCalendarProps {
  invoices: Invoice[];
  deadlines: Deadline[];
  customers: { id: string; name: string }[];
  onDeadlineCreate: (data: DeadlineFormValues) => Promise<void>;
  onDeadlineToggle: (deadline: Deadline) => Promise<void>;
}

export function PaymentCalendar(_props: PaymentCalendarProps): never {
  throw new PortStub(
    "src/extensions/general/calendar/components/PaymentCalendar.tsx:PaymentCalendar",
  );
}
