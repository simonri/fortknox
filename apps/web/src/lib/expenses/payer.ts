import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/expenses/payer.ts (purchasing.api.04): the "Vem betalade?" vocabulary and the utlägg
 * account rule, which the invoice inbox's payer select and RegisterExpenseDialog (integrations_core.web.04) read. The
 * types and PAYER_ORDER are copied as the TS wrote them; the two readers throw until purchasing ports the file.
 */
export type ExpensePayer = "owner" | "employee";
export type PayerChoice = "company" | "unpaid" | ExpensePayer;

/** Display order of the answers in the "Vem betalade?" select. */
export const PAYER_ORDER: readonly PayerChoice[] = [
  "company",
  "owner",
  "employee",
  "unpaid",
];

export type ExpenseLiabilityAccount = "2893" | "2820" | "2018" | "2890";

export function ownerFallbackName(
  _entityType: string | null | undefined,
): string {
  throw new PortStub("src/lib/expenses/payer.ts:ownerFallbackName");
}

export function resolveExpenseLiabilityAccount(
  _entityType: string | null | undefined,
  _payer: ExpensePayer,
): ExpenseLiabilityAccount {
  throw new PortStub(
    "src/lib/expenses/payer.ts:resolveExpenseLiabilityAccount",
  );
}
