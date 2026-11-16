import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/auth/BankIdAuth.tsx (auth.web.02), the BankID QR/app flow the settings BankID
 * row (BankIdSettings, tenancy.web.02) mounts while linking: renders nothing until the owner ports it. BankIdResult
 * is copied verbatim. Row: docs/port/manifest/stubs/tenancy.csv.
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
  /**
   * Render the idle button as the panel's primary action (filled pill) instead
   * of the default outline. Used by the login page, where BankID owns the
   * primary zone; register and settings keep the quieter outline.
   */
  hero?: boolean;
}

export function BankIdAuth(_props: BankIdAuthProps) {
  markPortStub("src/components/auth/BankIdAuth.tsx:BankIdAuth");
  return null;
}
