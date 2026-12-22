"use client";

/**
 * Stub of useSendOrderWays of Accounted's src/components/invoices/send-order/use-send-order.ts (invoicing.web.10) for
 * CustomerForm. It answers null, its value until the Peppol and digital mailbox reads have answered, so "Skickas som"
 * shows only for a customer whose card already holds a way.
 */
import type { SendOrderWay } from "@/lib/invoices/send-order";
import { markPortStub } from "@/lib/port-stub";

export function useSendOrderWays(_enabled = true): SendOrderWay[] | null {
  markPortStub(
    "src/components/invoices/send-order/use-send-order.ts:useSendOrderWays",
  );
  return null;
}
