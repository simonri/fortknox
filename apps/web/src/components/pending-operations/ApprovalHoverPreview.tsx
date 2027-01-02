"use client";

import type { ReactElement } from "react";
import { markPortStub } from "@/lib/port-stub";
import type { PendingOperation } from "@/types";

/**
 * Stub of Accounted's src/components/pending-operations/ApprovalHoverPreview.tsx (agent.web.07), for the rows of /pending
 * (agent.web.01): the button without its hover card. It wraps every waiting row's Godkänn, so it does not throw.
 */
export function ApprovalHoverPreview({
  children,
}: {
  op: Pick<
    PendingOperation,
    "id" | "operation_type" | "params" | "preview_data" | "title"
  >;
  lockedReason?: string | null;
  /** The button is disabled. */
  disabled: boolean;
  /** No card: the button opens a review of its own (a daily batch's Granska). */
  off?: boolean;
  /** The Godkänn button. */
  children: ReactElement;
}) {
  markPortStub(
    "src/components/pending-operations/ApprovalHoverPreview.tsx:ApprovalHoverPreview",
  );
  return children;
}
