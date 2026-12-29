// Stub of Accounted's src/components/signing/signing-client.ts (corporate.web.05): the sender's calls the årsredovisning's
// BankID signing and the stock count make (closing.web.02). Each call rejects with a PortStub, which its callers read as a failed request
// (no requests, no members); SigningClientError, signingErrorBody and the two doors (corporate.web.01) are the original values. Corporate replaces it with
// its port. Row: docs/port/manifest/stubs/closing.csv.

import { PortStub } from "@/lib/port-stub";
import type {
  CreatedSigningRequest,
  SigningRequestView,
} from "@/lib/signing/requests";

const stub = (name: string) =>
  new PortStub(`src/components/signing/signing-client.ts:${name}`);

export class SigningClientError extends Error {
  readonly body: unknown;
  readonly status: number;

  constructor(body: unknown, status: number) {
    super(`signing request failed (${status})`);
    this.name = "SigningClientError";
    this.body = body;
    this.status = status;
  }
}

/** The error envelope of a thrown call, for getErrorMessage; null for a network failure. */
export function signingErrorBody(error: unknown): unknown {
  return error instanceof SigningClientError ? error.body : null;
}

/** The public door: the mailed link's token routes. */
export function signerTokenBase(token: string): string {
  return `/signera/${encodeURIComponent(token)}`;
}

/** The member door: the logged-in member who is the signer. */
export function memberSignerBase(signerId: string): string {
  return `/signing/me/${encodeURIComponent(signerId)}`;
}

export async function listSigningRequests(_params: {
  annualReportVersionId?: string | null;
}): Promise<SigningRequestView[]> {
  throw stub("listSigningRequests");
}

export interface ArsredovisningSigningInput {
  signers: Array<{
    signatureId: string;
    email: string | null;
    userId: string | null;
    personalNumber: string | null;
  }>;
  message: string | null;
  expiresInDays: number;
  /** False for the one-sitting signing: the signer is the person at the screen, nobody is mailed. */
  sendEmail: boolean;
}

/**
 * Send a locked årsredovisning version to the board for BankID signing: one
 * signer per pending slot, each slot's name and role from the roster.
 */
export async function requestArsredovisningSigning(
  _fiscalPeriodId: string,
  _versionId: string,
  _input: ArsredovisningSigningInput,
): Promise<CreatedSigningRequest> {
  throw stub("requestArsredovisningSigning");
}

/**
 * One request. A completed request whose signed copy and evidence package
 * never landed is sealed again by this read, so a list that sees one asks here.
 */
export async function getSigningRequest(
  _signingRequestId: string,
): Promise<SigningRequestView> {
  throw stub("getSigningRequest");
}

export async function cancelSigningRequest(
  _signingRequestId: string,
): Promise<{ signing_request_id: string; cancelled: true }> {
  throw stub("cancelSigningRequest");
}

export interface SigningAvailabilityView {
  offered: boolean;
  available: boolean;
  arsredovisning: boolean;
}

/** What the active company may do with BankID signing (GET /api/signing/availability). */
export async function fetchSigningAvailability(): Promise<SigningAvailabilityView> {
  throw stub("fetchSigningAvailability");
}

/** The members of the active company (GET /api/company/members), as the signer picker needs them. */
export interface CompanyMemberOption {
  user_id: string;
  email: string;
  is_current_user: boolean;
}

export async function fetchCompanyMemberOptions(): Promise<
  CompanyMemberOption[]
> {
  throw stub("fetchCompanyMemberOptions");
}
