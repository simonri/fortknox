import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/bookkeeping/bas-catalog-client.ts (ledger.web.01), the session-cached BAS catalogue the
 * account pickers search (BookDirectlyDialog, integrations_core.web.03). SearchableAccount
 * (src/lib/bookkeeping/account-search.ts) is folded into the interface.
 */
export interface CatalogAccount {
  account_number: string;
  account_name: string;
  account_class: number;
  account_group: string;
  description: string | null;
}

export function loadBasCatalog(): Promise<CatalogAccount[]> {
  throw new PortStub(
    "src/lib/bookkeeping/bas-catalog-client.ts:loadBasCatalog",
  );
}
