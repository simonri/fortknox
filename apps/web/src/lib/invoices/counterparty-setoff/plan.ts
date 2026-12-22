// Web copy of setoffDefaultAmount of Accounted's src/lib/invoices/counterparty-setoff/plan.ts (invoicing.api.22), copied by parties.delta.02 for SetoffDialog. The plan and its eligibility rules are server code.
import { roundOre } from "@/lib/money";

/** The amount a set-off of the two takes when none is given: the smaller remaining amount. */
export function setoffDefaultAmount(
  invoice: { remaining: number },
  supplierInvoice: { remaining: number },
): number {
  return roundOre(
    Math.max(0, Math.min(invoice.remaining, supplierInvoice.remaining)),
  );
}
