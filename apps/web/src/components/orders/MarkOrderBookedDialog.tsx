"use client";

import { PortStub } from "@/lib/port-stub";
import type { WebshopOrder } from "@/types";

/**
 * Stub of Accounted's src/components/orders/MarkOrderBookedDialog.tsx (invoicing.web.07). /orders (invoicing.web.02) renders it only once "Markera som bokförd" on one row is chosen, so rendering throws until web.07 ports the dialog. Props copied. Row:
 * docs/port/manifest/stubs/invoicing.csv.
 */
interface MarkOrderBookedDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  order: WebshopOrder;
  onMarked: () => void;
}

export default function MarkOrderBookedDialog(
  _props: MarkOrderBookedDialogProps,
): never {
  throw new PortStub("src/components/orders/MarkOrderBookedDialog.tsx:default");
}
