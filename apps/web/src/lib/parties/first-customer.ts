import { fetchCustomers } from "@/lib/reference-data/fetchers";

/**
 * The customers read the settings invoice preview (InvoicePreviewCard) made with the browser Supabase client: one
 * non-archived customer of the company (`.from('customers').select('id').eq('company_id', id).is('archived_at', null)
 * .limit(1).maybeSingle()`), whose id the sample invoice is rendered for. Fortknox reads it through GET /customers,
 * which is scoped to the active company (the `companyId` the card passes is that company) and already leaves archived
 * rows out. Accounted's `.limit(1)` had no order; the route's first row (by name) is as good a sample. Rejects on
 * failure, as `if (error) throw error` did, so the card shows its error.
 */
export async function fetchFirstActiveCustomer(
  _companyId: string,
): Promise<{ id: string } | null> {
  const customers = await fetchCustomers();
  const first = customers[0];
  return first ? { id: first.id } : null;
}
