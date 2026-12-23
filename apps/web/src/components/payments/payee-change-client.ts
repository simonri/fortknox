import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/payments/payee-change-client.ts (banking.web.11): only the supplier invoice list's
 * markers. No invoice carries one, which is what the list shows when it cannot read GET
 * /supplier-invoices/payee-alerts (marker data only, never a gate there).
 */
export interface PayeeAlertMarker {
  supplier_invoice_id: string;
  alert: "changed" | "new_supplier_account";
  hold: "payee_unconfirmed" | "payee_rejected" | null;
}

export async function fetchPayeeAlertMarkers(): Promise<
  Map<string, PayeeAlertMarker>
> {
  markPortStub(
    "src/components/payments/payee-change-client.ts:fetchPayeeAlertMarkers",
  );
  return new Map();
}
