/**
 * The browser half of Accounted's src/lib/clients/aggregate.ts (the server half is api.teams.aggregate): the byrå
 * cockpit's row shapes as GET /clients answers them, and the client-side free-text filter ClientsTable runs.
 */

export type DeadlineUrgency = "overdue" | "action_needed" | "upcoming";

export interface ClientDeadline {
  title: string;
  dueDate: string;
  taxDeadlineType: string | null;
  urgency: DeadlineUrgency;
}

export interface ClientOverviewRow {
  companyId: string;
  name: string;
  orgNumber: string | null;
  /** Canonical "att bokföra" count (lib/worklist book_transaction predicate). */
  unbookedCount: number;
  /** Unconsumed inbox documents (lib/worklist inbox_document predicate). */
  inboxCount: number;
  nextDeadline: ClientDeadline | null;
  /** Latest posted verifikat date; null = nothing booked yet. */
  lastBookedDate: string | null;
  /**
   * Open deadlines sorted by due date (at most DEADLINES_PER_COMPANY_CAP).
   * Only present when the fetch layer was asked for them (portfolio reads
   * filter on a deadline KIND, which nextDeadline alone cannot answer); the
   * byrå cockpit payload does not carry them.
   */
  deadlines?: ClientDeadline[];
}

/** GET /clients: the byrå cockpit overview (fetchClientOverview's ClientOverview). */
export interface ClientOverview {
  team: { id: string; name: string };
  role: "owner" | "admin" | "member";
  clients: ClientOverviewRow[];
}

export function filterClientRows(
  rows: ClientOverviewRow[],
  query: string,
): ClientOverviewRow[] {
  const q = query.trim().toLowerCase();
  if (!q) return rows;
  const qDigits = q.replace(/[^0-9]/g, "");
  return rows.filter((row) => {
    if (row.name.toLowerCase().includes(q)) return true;
    const org = row.orgNumber ?? "";
    if (org.toLowerCase().includes(q)) return true;
    // "5560-1257" should match "5560125790": compare digits to digits.
    return qDigits.length > 0 && org.replace(/[^0-9]/g, "").includes(qDigits);
  });
}
