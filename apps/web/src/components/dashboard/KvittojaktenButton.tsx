"use client";

import type { AiClient } from "@/lib/onboarding/ai-clients";
import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/dashboard/KvittojaktenButton.tsx (reports.web.02), with its props, for the
 * receipt-hunt handoff in the invoice inbox's header (InvoiceInboxWorkspace, integrations_core.web.04). Rendering it
 * throws until reports ports it.
 */
export function KvittojaktenButton(_props: {
  clients: AiClient[];
  preferredClient?: AiClient;
  onOpen?: () => void;
  disabled?: boolean;
}): never {
  throw new PortStub(
    "src/components/dashboard/KvittojaktenButton.tsx:KvittojaktenButton",
  );
}
