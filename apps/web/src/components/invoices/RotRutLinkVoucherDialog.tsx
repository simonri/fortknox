"use client";

import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/invoices/RotRutLinkVoucherDialog.tsx (invoicing.web.05). /invoices/rot-rut (invoicing.web.02) renders it only for "Koppla befintligt verifikat", so rendering throws until web.05 ports the dialog. Props copied. Row:
 * docs/port/manifest/stubs/invoicing.csv.
 */
interface RotRutLinkVoucherDialogProps {
  request: { id: string; name: string; expected: number };
  onOpenChange: (open: boolean) => void;
  onLinked: () => void;
}

export default function RotRutLinkVoucherDialog(
  _props: RotRutLinkVoucherDialogProps,
): never {
  throw new PortStub(
    "src/components/invoices/RotRutLinkVoucherDialog.tsx:default",
  );
}
