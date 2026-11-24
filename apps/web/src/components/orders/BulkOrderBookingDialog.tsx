"use client";

import { PortStub } from "@/lib/port-stub";
import type { WebshopOrder, WebshopStoreSettings } from "@/types";

/**
 * Stub of Accounted's src/components/orders/BulkOrderBookingDialog.tsx (invoicing.web.07). /orders (invoicing.web.02) renders it only once the bulk Bokför sweep is chosen, so rendering throws until web.07 ports the dialog. Props copied. Row:
 * docs/port/manifest/stubs/invoicing.csv.
 */
interface BulkOrderBookingDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  orders: WebshopOrder[];
  settingsFor: (order: WebshopOrder) => WebshopStoreSettings | null;
  /** Called after the server processed the batch (also on partial failure). */
  onBooked: () => void;
}

export default function BulkOrderBookingDialog(
  _props: BulkOrderBookingDialogProps,
): never {
  throw new PortStub(
    "src/components/orders/BulkOrderBookingDialog.tsx:default",
  );
}
