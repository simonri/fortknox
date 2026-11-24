"use client";

import { PortStub } from "@/lib/port-stub";
import type { SalesOrder } from "@/types";

/**
 * Stub of Accounted's src/components/sales-orders/SalesOrderForm.tsx (invoicing.web.07). /sales-orders/$id/edit (invoicing.web.02) renders it once the order has loaded and /sales-orders/new (invoicing.web.03) on every visit, so rendering throws until web.07 ports the form. Props copied. Row:
 * docs/port/manifest/stubs/invoicing.csv.
 */
interface SalesOrderFormProps {
  mode: "create" | "edit";
  initial?: SalesOrder;
}

export default function SalesOrderForm(_props: SalesOrderFormProps): never {
  throw new PortStub("src/components/sales-orders/SalesOrderForm.tsx:default");
}
