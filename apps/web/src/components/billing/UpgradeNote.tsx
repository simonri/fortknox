import type { ReactNode } from "react";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/billing/UpgradeNote.tsx (billing.web.01), the paywall note the settings
 * Skatteverket panel (SkatteverketConnectPanel, tenancy.web.01) renders when the capability is missing: renders
 * nothing until the owner ports it. Row: docs/port/manifest/stubs/tenancy.csv.
 */
export function UpgradeNote(_props: {
  children?: ReactNode;
  className?: string;
  /** The link's text (PeppolReceiveSettings passes its own). */
  linkLabel?: string;
}) {
  markPortStub("src/components/billing/UpgradeNote.tsx:UpgradeNote");
  return null;
}
