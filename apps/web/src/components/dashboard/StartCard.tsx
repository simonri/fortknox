"use client";

import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/dashboard/StartCard.tsx (reports.web.02), with its props, for the invoice
 * inbox's onboarding card (InvoiceInboxWorkspace, integrations_core.web.04). Rendering it throws until reports ports
 * it. The card names are opaque until then.
 */
interface StartCardAction {
  label: string;
  href?: string;
  onClick?: () => void;
}

export interface StartCardProps {
  card: string;
  layout: "side-right" | "bleed-left" | "center";
  title: string;
  body: string;
  eyebrow?: string;
  primary: StartCardAction;
  secondary?: StartCardAction;
  floatIcons?: boolean;
  dense?: boolean;
  onDismiss?: () => void;
  dismissLabel?: string;
  className?: string;
}

export function StartCard(_props: StartCardProps): never {
  throw new PortStub("src/components/dashboard/StartCard.tsx:StartCard");
}
