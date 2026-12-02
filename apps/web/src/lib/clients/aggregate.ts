/**
 * The browser half of Accounted's src/lib/clients/aggregate.ts (the server half is api.teams.aggregate): the byrå
 * cockpit's row shapes as GET /byra/overview answers them, and the client-side free-text filter ClientsTable runs.
 */

import type { AttestQueues } from "@/lib/supplier-invoices/attest-queues";

export type DeadlineUrgency = "overdue" | "action_needed" | "upcoming";

export interface ClientDeadline {
  title: string;
  dueDate: string;
  taxDeadlineType: string | null;
  urgency: DeadlineUrgency;
}

/**
 * Where a client stands in the Enable Banking to Open Payments switch, as the
 * cockpit column shows it: pending (byt senast), stopped (the deadline has
 * passed with the switch not made), uncovered (banks Open Payments does not
 * reach: file import), done (switched, or connected anew).
 */
export type ClientBankSwitchState =
  | "pending"
  | "stopped"
  | "uncovered"
  | "done";

export interface ClientBankSwitch {
  state: ClientBankSwitchState;
  /** The campaign deadline (ISO date). */
  deadline: string;
  daysLeft: number;
  /** The banks still to switch (pending, stopped) or unreachable (uncovered); empty when done. */
  banks: string[];
}

export interface ClientOverviewRow {
  companyId: string;
  name: string;
  orgNumber: string | null;
  /** The byrå's own customer number for the client (companies.byra_client_number); null when unset. */
  clientNumber: string | null;
  /** Canonical "att bokföra" count (lib/worklist book_transaction predicate). */
  unbookedCount: number;
  /** Unconsumed inbox documents (lib/worklist inbox_document predicate). */
  inboxCount: number;
  nextDeadline: ClientDeadline | null;
  /** Latest posted verifikat date; null = nothing booked yet. */
  lastBookedDate: string | null;
  /**
   * The client's state in the bank connection switch campaign. Only present
   * when the fetch layer was asked for it and the campaign is on (the byrå
   * cockpit); null for a client the campaign does not apply to or that never
   * had a bank feed.
   */
  bankSwitch?: ClientBankSwitch | null;
  /**
   * The client's attest queues (lib/supplier-invoices/attest-queues.ts):
   * invoices waiting for the client's attest and the ones ready to pay.
   * Only present when the fetch layer was asked for them (the byrå client
   * list); null for a client without an attest step (no policy, policy off,
   * kontantmetoden), which the columns show as a dash.
   */
  attest?: AttestQueues | null;
  /**
   * Open deadlines sorted by due date (at most DEADLINES_PER_COMPANY_CAP).
   * Only present when the fetch layer was asked for them (portfolio reads
   * filter on a deadline KIND, which nextDeadline alone cannot answer); the
   * byrå cockpit payload does not carry them.
   */
  deadlines?: ClientDeadline[];
}

/** GET /byra/overview: the byrå cockpit overview (fetchClientOverview's ClientOverview). */
export interface ClientOverview {
  team: { id: string; name: string };
  role: "owner" | "admin" | "member";
  clients: ClientOverviewRow[];
}

/** Case-insensitive free-text filter on name, the byrå's customer number and org number. */
export function filterClientRows(
  rows: ClientOverviewRow[],
  query: string,
): ClientOverviewRow[] {
  const q = query.trim().toLowerCase();
  if (!q) return rows;
  const qDigits = q.replace(/[^0-9]/g, "");
  return rows.filter((row) => {
    if (row.name.toLowerCase().includes(q)) return true;
    if (row.clientNumber?.toLowerCase().includes(q)) return true;
    const org = row.orgNumber ?? "";
    if (org.toLowerCase().includes(q)) return true;
    // "5560-1257" should match "5560125790": compare digits to digits.
    return qDigits.length > 0 && org.replace(/[^0-9]/g, "").includes(qDigits);
  });
}
