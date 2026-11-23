"use client";

import { PortStub } from "@/lib/port-stub";

export type VoucherPickerMode = "customer_invoice" | "supplier_invoice";

interface LinkVoucherPickerProps {
  invoiceId: string;
  invoiceCurrency: string;
  onLinked: () => void;
  onCancel: () => void;
  mode?: VoucherPickerMode;
  accountingMethod?: "accrual" | "cash";
}

/**
 * Stub of Accounted's src/components/invoices/LinkVoucherPicker.tsx (invoicing.web.05), with its props, for the
 * "Befintligt verifikat" tab of the supplier-invoice pay dialog (purchasing.web.02). Rendering it throws until
 * invoicing ports it.
 */
export default function LinkVoucherPicker(
  _props: LinkVoucherPickerProps,
): never {
  throw new PortStub("src/components/invoices/LinkVoucherPicker.tsx:default");
}
