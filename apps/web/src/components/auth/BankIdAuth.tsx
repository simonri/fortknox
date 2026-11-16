import { PortStub } from "@/lib/port-stub";

/*
 * Stub of Accounted's src/components/auth/BankIdAuth.tsx (auth.web.02). The login and signup pages (auth.web.01)
 * render it only when FORTKNOX_BANKID_ENABLED is "true". Its routes (/extensions/ext/tic/bankid/*) are
 * company_lookup's TIC adapter, and its login completion needs the Auth0 exchange that PLAN 9 still has to choose,
 * so auth.web.02 ports it once both exist (DECISIONS 2026-11-16 auth.web.01). The result type is Accounted's,
 * verbatim, because the pages consume it.
 */

export interface BankIdResult {
  tokenHash?: string;
  type?: string;
  isNewUser?: boolean;
  error?:
    | "no_account"
    | "already_linked"
    | "session_invalid"
    | "service_unavailable"
    | "email_unconfirmed";
  /** Server-provided Swedish explanation for errors that carry one (e.g. email_unconfirmed). */
  message?: string;
  givenName?: string;
  surname?: string;
  /** Non-secret id that binds this tab to the shared server-held flow. */
  flowId?: string;
}

interface BankIdAuthProps {
  mode: "login" | "signup" | "link";
  onComplete: (result: BankIdResult) => void;
  hero?: boolean;
}

export function BankIdAuth(_props: BankIdAuthProps): never {
  throw new PortStub("src/components/auth/BankIdAuth.tsx:BankIdAuth");
}
