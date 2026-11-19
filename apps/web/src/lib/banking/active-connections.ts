import { fetchBankConnections } from "@/lib/banking/panel-reads";

/**
 * The bank_connections read the settings connections list (ConnectionsSettingsContent) made with the browser Supabase
 * client: the company's active connections' bank names (`.from('bank_connections').select('bank_name')
 * .eq('company_id', id).eq('status', 'active')`). Fortknox reads the panel's GET /bank-connections (the active
 * company's connections, api.open_banking.panel_reads) and keeps the active rows of `companyId`. A failed read
 * resolves to no rows, as `data ?? []` did over supabase-js's `{ data: null, error }`. The API orders newest first,
 * where PostgREST's order was unspecified (the list names the first row's bank).
 */
export async function fetchActiveBankConnections(
  companyId: string,
): Promise<Array<{ bank_name: string | null }>> {
  const { data } = await fetchBankConnections();
  return (data ?? [])
    .filter((c) => c.company_id === companyId && c.status === "active")
    .map((c) => ({ bank_name: c.bank_name ?? null }));
}
