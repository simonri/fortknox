import { PortStub } from "@/lib/port-stub";

/**
 * Stub of the customers read the settings invoice preview (InvoicePreviewCard, tenancy.web.01) made with the browser
 * Supabase client: one non-archived customer of the company (`.from('customers').select('id').eq('company_id', id)
 * .is('archived_at', null).limit(1).maybeSingle()`), whose id the sample invoice is rendered for. parties owns the
 * table and replaces this with a read over its API. Row: docs/port/manifest/stubs/tenancy.csv.
 */
export async function fetchFirstActiveCustomer(
  _companyId: string,
): Promise<{ id: string } | null> {
  throw new PortStub(
    "src/components/settings/InvoicePreviewCard.tsx:customers read",
  );
}
