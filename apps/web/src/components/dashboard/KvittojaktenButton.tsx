"use client";

import type { AiClient } from "@/lib/onboarding/ai-clients";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/dashboard/KvittojaktenButton.tsx (reports.web.02), with its props, for the
 * receipt-hunt handoff in the invoice inbox's header (InvoiceInboxWorkspace, integrations_core.web.04). The inbox
 * mounts it whenever GET /receipt-hunt/agent-handoff answers, so it renders nothing and marks itself instead of
 * throwing; reports replaces this file with the port.
 */
export function KvittojaktenButton(_props: {
  clients: AiClient[];
  preferredClient?: AiClient;
  onOpen?: () => void;
  disabled?: boolean;
}) {
  markPortStub(
    "src/components/dashboard/KvittojaktenButton.tsx:KvittojaktenButton",
  );
  return null;
}
