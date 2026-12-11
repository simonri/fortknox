"use client";

import { markPortStub } from "@/lib/port-stub";
import type { ReminderOverview } from "@/lib/reminders/overview";

/**
 * Non-throwing stub of src/components/reminders/TurnOnRemindersSheet.tsx (invoicing.web.11, row in
 * docs/port/manifest/stubs/tenancy.csv): the sheet that turns automatic reminders on or off and saves their days.
 * Renders nothing; SendingSettingsContent mounts it only while REMINDERS_SENDING_ENABLED, which is off.
 */
export function TurnOnRemindersSheet(_: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onChanged: (overview: ReminderOverview) => void;
}) {
  markPortStub(
    "src/components/reminders/TurnOnRemindersSheet.tsx:TurnOnRemindersSheet",
  );
  return null;
}
