import { PortStub } from "@/lib/port-stub";

/**
 * Stub of the MFA calls in Accounted's src/lib/auth/session-client.ts (auth.api.05) that SecurityKeySettings reads,
 * added by tenancy.delta.04. Under Auth0 the factors are auth's to serve (PLAN 4.4); auth's port of session-client
 * replaces this file. Types and the pure factor filter are copied as the pin spells them; every server call throws
 * PortStub. Row: docs/port/manifest/stubs/tenancy.csv.
 */

export { isInsufficientAal } from "@/lib/auth/mfa-factors";

export interface AuthClientError {
  /** GoTrue's error code where there is one (invalid_credentials, insufficient_aal, ...). */
  code?: string;
  /** Swedish message from the server (already localised). */
  message: string;
  message_en?: string;
  status: number;
}

interface CallResult<T> {
  data: T | null;
  error: AuthClientError | null;
}

export interface AssuranceLevels {
  currentLevel: string | null;
  nextLevel: string | null;
}

export interface MfaFactor {
  id: string;
  factor_type: string;
  status: string;
  friendly_name: string | null;
}

export interface MfaStatus extends AssuranceLevels {
  factors: MfaFactor[];
}

export async function fetchMfaStatus(): Promise<MfaStatus | null> {
  throw new PortStub("src/lib/auth/session-client.ts:fetchMfaStatus");
}

/** Verified security-key (WebAuthn) factors, crm#1448. */
export function verifiedWebauthnFactors(status: MfaStatus | null): MfaFactor[] {
  return (
    status?.factors.filter(
      (factor) =>
        factor.factor_type === "webauthn" && factor.status === "verified",
    ) ?? []
  );
}

export interface WebauthnCeremony {
  factorId: string;
  challengeId: string;
  publicKey: Record<string, unknown>;
}

/** Start a security-key enrolment: a new factor plus its creation options. */
export async function enrollWebauthn(
  _friendlyName?: string,
): Promise<CallResult<WebauthnCeremony>> {
  throw new PortStub("src/lib/auth/session-client.ts:enrollWebauthn");
}

/** Finish a ceremony; on success the session is AAL2. */
export async function verifyWebauthn(_input: {
  factorId: string;
  challengeId: string;
  type: "create" | "request";
  credential: Record<string, unknown>;
}): Promise<{ error: AuthClientError | null }> {
  throw new PortStub("src/lib/auth/session-client.ts:verifyWebauthn");
}

export async function unenrollFactor(
  _factorId: string,
): Promise<{ error: AuthClientError | null }> {
  throw new PortStub("src/lib/auth/session-client.ts:unenrollFactor");
}

/**
 * End every session of the user at the auth server, this one included, then
 * leave for /login (which says so when the other devices were not confirmed).
 */
export async function signOutEverywhereAndLeave(): Promise<void> {
  throw new PortStub(
    "src/lib/auth/session-client.ts:signOutEverywhereAndLeave",
  );
}
