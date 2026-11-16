import { PortStub } from "@/lib/port-stub";

/**
 * Stub of the bank_connections read the settings connections list (ConnectionsSettingsContent, tenancy.web.01) made
 * with the browser Supabase client: the company's active connections' bank names (`.from('bank_connections')
 * .select('bank_name').eq('company_id', id).eq('status', 'active')`). banking owns the table and replaces this with a
 * read over its API; the list reads it best-effort, so the stub's rejection shows the bank row without a state, as a
 * failed read did. Row: docs/port/manifest/stubs/tenancy.csv.
 */
export async function fetchActiveBankConnections(
  _companyId: string,
): Promise<Array<{ bank_name: string | null }>> {
  throw new PortStub(
    "src/components/settings/sections/ConnectionsSettingsContent.tsx:bank_connections read",
  );
}
