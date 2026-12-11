"use client";

import type { ToastActionElement } from "@fortknox/ui/components/toast";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/collections/settlements-toast-action.tsx (invoicing.web.09), with its exports:
 * the toast action that leads a refused storno of a collected payment to Avräkningar. The reversal hook calls it on
 * every refused storno, so it answers undefined (no action, the toast still says why) instead of throwing; invoicing
 * replaces this file with the port.
 */
export const COLLECTED_PAYMENT_STORNO_REFUSAL =
  "CANNOT_REVERSE_COLLECTED_PAYMENT";

export function settlementsToastAction(
  _body: unknown,
  _label: string,
): ToastActionElement | undefined {
  markPortStub(
    "src/components/collections/settlements-toast-action.tsx:settlementsToastAction",
  );
  return undefined;
}
