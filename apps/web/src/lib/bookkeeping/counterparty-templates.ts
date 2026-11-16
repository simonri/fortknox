import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/bookkeeping/counterparty-templates.ts (bookkeeping.api.04) formatCounterpartyName,
 * which the settings counterparty templates panel (CounterpartyTemplatesPanel, tenancy.web.01) renders names with
 * and BookDirectlyDialog (integrations_core.web.03) uses to name the supplier a cost account was learned from;
 * bookkeeping replaces it with the port. Row: docs/port/manifest/stubs/tenancy.csv.
 */
export function formatCounterpartyName(_name: string): string {
  throw new PortStub(
    "src/lib/bookkeeping/counterparty-templates.ts:formatCounterpartyName",
  );
}
