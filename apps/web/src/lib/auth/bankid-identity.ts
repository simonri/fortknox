import { apiFetch } from "@/lib/extensions/api-fetch";

/** The caller's linked BankID identity, as the settings row shows it. */
export interface BankIdIdentity {
  given_name: string | null;
  surname: string | null;
  linked_at: string;
}

/**
 * The bankid_identities read the settings BankID row (BankIdSettings) made with the browser Supabase client: the
 * signed-in user's own row (`.from('bankid_identities').select('given_name, surname, linked_at').eq('user_id',
 * user.id).maybeSingle()`). Fortknox reads it over GET /auth/bankid-identity (api.auth.bankid_identity), which answers
 * the same three columns or `{ data: null }`. Any failure resolves null, which is what that read handed back on an
 * error (`{ data: null }`): the row shows "not linked" instead of a skeleton that never settles (the component's
 * effect has no catch).
 */
export async function fetchOwnBankIdIdentity(): Promise<BankIdIdentity | null> {
  const res = await apiFetch("/auth/bankid-identity", {
    cache: "no-store",
  }).catch(() => null);
  if (!res?.ok) return null;
  const body = (await res.json().catch(() => null)) as {
    data?: BankIdIdentity | null;
  } | null;
  return body?.data ?? null;
}
