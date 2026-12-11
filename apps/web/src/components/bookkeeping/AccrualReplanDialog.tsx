"use client";

import { markPortStub } from "@/lib/port-stub";
import type { AccrualSchedule, AccrualScheduleInstallment } from "@/types";

/**
 * Stub of Accounted's src/components/bookkeeping/AccrualReplanDialog.tsx (bookkeeping.web.09), with its exports and
 * props: "Ändra periodisering", previewed and committed through PATCH /api/bookkeeping/accruals/{id}, which
 * bookkeeping has not ported. The periodiseringar page mounts the dialog on every render, so it renders nothing and
 * canReplanSchedule offers no re-plan door; bookkeeping replaces this file with the port.
 */
export type ReplannableSchedule = Pick<
  AccrualSchedule,
  | "id"
  | "status"
  | "direction"
  | "balance_account"
  | "description"
  | "period_start"
  | "period_end"
  | "release_day"
> & { installments: Pick<AccrualScheduleInstallment, "status">[] };

export function canReplanSchedule(
  _schedule: ReplannableSchedule | null | undefined,
): boolean {
  markPortStub(
    "src/components/bookkeeping/AccrualReplanDialog.tsx:canReplanSchedule",
  );
  return false;
}

export function AccrualReplanDialog(_props: {
  schedule: ReplannableSchedule | null;
  onOpenChange: (open: boolean) => void;
  onReplanned: () => void;
}) {
  markPortStub(
    "src/components/bookkeeping/AccrualReplanDialog.tsx:AccrualReplanDialog",
  );
  return null;
}
