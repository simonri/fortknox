// Port of Accounted's src/lib/cash-accounts/ledger-change-client.ts (banking.api.13; ported early by banking.delta.07).
/**
 * Browser side of the ledger-account change (crm#1395, crm#1387): preview and
 * apply PATCH /api/bank/connections/:id/ledgers, the one door for every bank
 * connection (lib/cash-accounts/ledger-change.ts). Used by the bank account
 * rows under a connection and by the ledger suggestion's button.
 *
 * Client-only (relative URLs). No React here.
 */

import { apiFetch } from "@/lib/extensions/api-fetch";

/** lib/cash-accounts/ledger-change.ts LedgerChangeMove, the wire shape. */
export interface LedgerChangeMove {
  uid: string;
  name: string | null;
  iban_last4: string | null;
  currency: string;
  cash_account_id: string | null;
  /** The ledger account the account books on now; null when it has none yet. */
  from_ledger: string | null;
  to_ledger: string;
  /** Bank rows already booked on from_ledger: their verifikat stay there. */
  booked_rows: number;
  /** Bank rows not booked yet: they book on to_ledger from now on. */
  unbooked_rows: number;
  /** The account moves because another account asked for its ledger account. */
  swapped: boolean;
}

export interface LedgerChangeAccount {
  uid: string;
  ledger_account: string;
}

/** A refused or failed request: `message` is the server's sentence when it gave one. */
export class LedgerChangeError extends Error {
  readonly reason: string | null;
  readonly status: number;
  constructor(reason: string | null, status: number) {
    super(reason ?? `ledger change failed (${status})`);
    this.reason = reason;
    this.status = status;
    this.name = "LedgerChangeError";
  }
}

function ledgersUrl(connectionId: string, dryRun: boolean): string {
  return `/bank/connections/${encodeURIComponent(connectionId)}/ledgers${dryRun ? "?dry_run=true" : ""}`;
}

async function send(
  connectionId: string,
  accounts: readonly LedgerChangeAccount[],
  dryRun: boolean,
): Promise<LedgerChangeMove[]> {
  let response: Response;
  try {
    response = await apiFetch(ledgersUrl(connectionId, dryRun), {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ accounts }),
    });
  } catch {
    throw new LedgerChangeError(null, 0);
  }
  const body = (await response.json().catch(() => null)) as {
    data?: { moves?: LedgerChangeMove[] };
    error?: string | { message?: string };
  } | null;
  if (!response.ok) {
    const message =
      typeof body?.error === "string" ? body.error : body?.error?.message;
    throw new LedgerChangeError(
      typeof message === "string" && message ? message : null,
      response.status,
    );
  }
  return body?.data?.moves ?? [];
}

/** What the change would do: every account that moves, with its booked and unbooked rows. Writes nothing. */
export function previewLedgerChange(
  connectionId: string,
  accounts: readonly LedgerChangeAccount[],
): Promise<LedgerChangeMove[]> {
  return send(connectionId, accounts, true);
}

/** Make the change. Answers the moves that were made. */
export function applyLedgerChange(
  connectionId: string,
  accounts: readonly LedgerChangeAccount[],
): Promise<LedgerChangeMove[]> {
  return send(connectionId, accounts, false);
}
