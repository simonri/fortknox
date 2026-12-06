import { apiFetch } from "@/lib/extensions/api-fetch";

/**
 * The part of Accounted's src/components/payments/payments-client.ts (banking.web.11's row) the settings payment
 * accounts read: the company's registered giro numbers (GET /api/payments/giro-numbers), copied by tenancy.delta.04.
 * The rest of the client (payment orders, batches, usage, creditor lookups) comes with banking's port of the file.
 * Fortknox: the route is the API's /payments/giro-numbers through apiFetch; until banking serves it the read fails,
 * which the settings treat as no picks.
 */

export type CreditorLookupReason =
  | "premium_not_enabled"
  | "provider_refused"
  | "not_found"
  | "invalid_number"
  | "org_number_missing";

export interface RegisteredGiroNumber {
  number: string;
  type: "bankgiro" | "plusgiro";
  name: string | null;
}

export interface CompanyGiroNumbersResult {
  enabled: boolean;
  available: boolean;
  reason: CreditorLookupReason | null;
  giro_numbers: RegisteredGiroNumber[];
}

/** A refused payments request: the response body and its status. */
export class PaymentsClientError extends Error {
  readonly body: unknown;
  readonly status: number;

  constructor(body: unknown, status: number) {
    super(`payments request failed (${status})`);
    this.name = "PaymentsClientError";
    this.body = body;
    this.status = status;
  }

  get code(): string | null {
    const code = (this.body as { error?: { code?: unknown } } | null)?.error
      ?.code;
    return typeof code === "string" ? code : null;
  }
}

/** Accounted's send(), the read form this copy needs (no body). */
async function send<T>(input: string): Promise<T> {
  const res = await apiFetch(input);
  let body: unknown = null;
  try {
    body = await res.json();
  } catch {
    body = null;
  }
  if (!res.ok) throw new PaymentsClientError(body, res.status);
  return (body as { data: T }).data;
}

export function fetchCompanyGiroNumbers(): Promise<CompanyGiroNumbersResult> {
  return send<CompanyGiroNumbersResult>("/payments/giro-numbers");
}
