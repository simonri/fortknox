"use client";

import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/dashboard/StartCard.tsx (reports.web.02), with its props, for the invoice
 * inbox's onboarding card (InvoiceInboxWorkspace, integrations_core.web.04) and the invoice list's empty state
 * (invoicing.web.02). It marks itself and renders nothing until reports ports it: the list shows it to every company
 * without invoices, and a throw there would blank /invoices on a new company's first visit. The card names are opaque
 * until then.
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

export function StartCard(_props: StartCardProps): null {
  markPortStub("src/components/dashboard/StartCard.tsx:StartCard");
  return null;
}
