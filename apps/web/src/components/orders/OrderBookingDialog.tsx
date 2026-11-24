"use client";

import { PortStub } from "@/lib/port-stub";
import type { WebshopOrder, WebshopStoreSettings } from "@/types";

/**
 * Stub of Accounted's src/components/orders/OrderBookingDialog.tsx (invoicing.web.07). /orders (invoicing.web.02) renders it only once Bokför on one row is chosen, so rendering throws until web.07 ports the dialog. Props copied. Row:
 * docs/port/manifest/stubs/invoicing.csv.
 */
interface OrderBookingDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  order: WebshopOrder;
  storeSettings: WebshopStoreSettings | null;
  onBooked: () => void;
  onSettingsSaved: (settings: WebshopStoreSettings) => void;
}

export default function OrderBookingDialog(
  _props: OrderBookingDialogProps,
): never {
  throw new PortStub("src/components/orders/OrderBookingDialog.tsx:default");
}
