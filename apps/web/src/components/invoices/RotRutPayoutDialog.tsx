"use client";

import { PortStub } from "@/lib/port-stub";
import type { DeductionType } from "@/types";

/**
 * Stub of Accounted's src/components/invoices/RotRutPayoutDialog.tsx (invoicing.web.05). The invoice list (?rot-rut) and /invoices/rot-rut (?new) render it only to open it (invoicing.web.02), so rendering throws until web.05 ports the dialog. Props copied. Row:
 * docs/port/manifest/stubs/invoicing.csv.
 */
interface RotRutPayoutDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  canWrite: boolean;
  /** The list to open on (defaults to ROT). */
  initialType?: DeductionType;
  /** An invoice to open the list on: its payment year, its row expanded. */
  focusInvoiceId?: string | null;
}

export default function RotRutPayoutDialog(
  _props: RotRutPayoutDialogProps,
): never {
  throw new PortStub("src/components/invoices/RotRutPayoutDialog.tsx:default");
}
