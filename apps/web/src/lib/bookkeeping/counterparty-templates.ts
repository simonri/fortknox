import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/bookkeeping/counterparty-templates.ts formatCounterpartyName (bookkeeping.api.04),
 * which BookDirectlyDialog (integrations_core.web.03) uses to name the supplier a cost account was learned from.
 */
export function formatCounterpartyName(_name: string): string {
  throw new PortStub(
    "src/lib/bookkeeping/counterparty-templates.ts:formatCounterpartyName",
  );
}
