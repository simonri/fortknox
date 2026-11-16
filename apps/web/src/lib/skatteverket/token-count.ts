import { PortStub } from "@/lib/port-stub";

/**
 * Stub of the skatteverket_tokens count the settings connections list (ConnectionsSettingsContent, tenancy.web.01)
 * made with the browser Supabase client: the signed-in user's tokens for the company (each user signs their own BankID
 * consent; `.from('skatteverket_tokens').select('id', { count: 'exact', head: true }).eq('company_id', id)
 * .eq('user_id', user.id)`, 0 without a session). skatteverket owns the table and replaces this with a read over its
 * API; the list reads it best-effort, so the stub's rejection shows the row without a state, as a failed read did.
 * Row: docs/port/manifest/stubs/tenancy.csv.
 */
export async function countOwnSkatteverketTokens(
  _companyId: string,
): Promise<number> {
  throw new PortStub(
    "src/components/settings/sections/ConnectionsSettingsContent.tsx:skatteverket_tokens count",
  );
}
