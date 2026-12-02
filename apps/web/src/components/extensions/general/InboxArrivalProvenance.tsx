"use client";

import type { ReactNode } from "react";
import { markPortStub } from "@/lib/port-stub";

/**
 * Placeholder for Accounted's src/components/extensions/general/InboxArrivalProvenance.tsx (integrations_core.web.06),
 * with its props. The block reads GET /api/documents/:id/arrivals and words it through lib/intake/arrival-display
 * (documents) and the session user (auth), none of which is ported yet, so web.06 ports it after them. Until then it
 * renders what the real block shows for an item with no arrival recorded or a failed read: the `fallback` (the
 * email metadata) in the full variant, nothing in the others. It marks itself; web.06 replaces this file.
 */
export function InboxArrivalProvenance({
  fallback,
  variant = "full",
}: {
  /** The item's document; null for a placeholder or a mail-body item without one. */
  documentId: string | null;
  /** The item's channel_context.mail_provider, for the connected-mailbox line. */
  mailProvider?: string | null;
  fallback?: ReactNode;
  variant?: "full" | "original_link" | "note";
  withNote?: boolean;
  formatDate?: (iso: string) => string;
}) {
  markPortStub(
    "src/components/extensions/general/InboxArrivalProvenance.tsx:InboxArrivalProvenance",
  );
  return variant === "full" ? (fallback ?? null) : null;
}
