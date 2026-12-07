"use client";

import { markPortStub } from "@/lib/port-stub";

/**
 * Non-throwing stub of src/components/settings/DirectBookingToggle.tsx (tenancy.web.08, row
 * in docs/port/manifest/stubs/tenancy.csv): the switch for whether a settled suggestion books with one click (accounted#130). Renders nothing until
 * the settings PUT takes direct_booking_enabled (platform.delta.03's UpdateSettingsSchema strips it, so the switch would never save).
 */
export function DirectBookingToggle() {
  markPortStub(
    "src/components/settings/DirectBookingToggle.tsx:DirectBookingToggle",
  );
  return null;
}
