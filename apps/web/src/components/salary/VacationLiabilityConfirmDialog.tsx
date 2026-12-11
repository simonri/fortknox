"use client";

import { useEffect } from "react";
import { markPortStub } from "@/lib/port-stub";

/**
 * Non-throwing stub of src/components/salary/VacationLiabilityConfirmDialog.tsx:VacationLiabilityMethodDialog
 * (salary.web.05, row in docs/port/manifest/stubs/tenancy.csv): the confirm that previews and books a change of how
 * semesterlöneskulden is booked, over POST /salary/vacation-liability/method (salary, not served yet). Renders
 * nothing and closes itself at once, so VacationLiabilitySettings drops the pending choice and its select shows the
 * saved method again: nothing is saved until salary ports the dialog.
 */
export function VacationLiabilityMethodDialog({
  open,
  onOpenChange,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  method: "accrual" | "remeasure";
  onDone: (method: "accrual" | "remeasure") => void;
}) {
  markPortStub(
    "src/components/salary/VacationLiabilityConfirmDialog.tsx:VacationLiabilityMethodDialog",
  );
  useEffect(() => {
    if (open) onOpenChange(false);
  }, [open, onOpenChange]);
  return null;
}
