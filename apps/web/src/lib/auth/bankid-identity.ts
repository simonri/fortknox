import { markPortStub } from "@/lib/port-stub";

/** The caller's linked BankID identity, as the settings row shows it. */
export interface BankIdIdentity {
  given_name: string | null;
  surname: string | null;
  linked_at: string;
}

/**
 * Stub of the bankid_identities read the settings BankID row (BankIdSettings, tenancy.web.02) made with the browser
 * Supabase client: the signed-in user's own row (`.from('bankid_identities').select('given_name, surname,
 * linked_at').eq('user_id', user.id).maybeSingle()`). auth owns the table and replaces this with a read over its
 * API. Until then it resolves null, which is what that read handed back on any error (`{ data: null }`): the row
 * shows "not linked" instead of a skeleton that never settles (the component's effect has no catch). Row:
 * docs/port/manifest/stubs/tenancy.csv.
 */
export async function fetchOwnBankIdIdentity(): Promise<BankIdIdentity | null> {
  markPortStub(
    "src/components/settings/BankIdSettings.tsx:bankid_identities read",
  );
  return null;
}
