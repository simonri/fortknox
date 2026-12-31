/**
 * Oracle for arkiv.api.02 part 1: the fact vocabulary, the facts a record and the sources of record assert, a proposed fact's
 * first complaint, merchant keys, the company graph and the subgraph around a record. Recorded by record_arkiv_api02_part1.py.
 */

import { deriveFacts } from "@/lib/arkiv/facts/derive";
import {
  companyFactsFrom,
  type LedgerLine,
} from "@/lib/arkiv/facts/derive-company";
import { PREDICATES } from "@/lib/arkiv/facts/predicates";
import { buildCompanyGraph } from "@/lib/arkiv/graph/build";
import {
  isPaymentText,
  merchantKey,
  merchantLabel,
} from "@/lib/arkiv/graph/merchant-key";
import { neighbourhoodOf } from "@/lib/arkiv/graph/neighbourhood";
import { ArkivProposeFactParamsSchema } from "@/lib/pending-operations/schemas/arkiv-propose-fact";

const snake = (row: Record<string, unknown>) =>
  Object.fromEntries(
    Object.entries(row).map(([key, value]) => [
      key.replace(/[A-Z]/g, (c) => `_${c.toLowerCase()}`),
      value,
    ]),
  );

export const predicates = () =>
  Object.values(PREDICATES).map((p) => snake({ ...p }));

export const recordFacts = (
  schemaType: string,
  payload: any,
  reviewFields: string[],
) =>
  deriveFacts({ schemaType, payload, reviewFields }).map((f) =>
    snake({ ...f }),
  );

export function companyFacts(input: any) {
  const { account_names, lines, held, ...rest } = input;
  return companyFactsFrom({
    ...rest,
    lines: lines.map(
      ([account_number, entry_date, debit, credit]: [
        string,
        string,
        number,
        number,
      ]): LedgerLine => ({ account_number, entry_date, debit, credit }),
    ),
    accountName: (account) => account_names[account] ?? null,
    heldByHigherTrust: new Set(held),
  }).map((f) => snake({ ...f }));
}

/** The first issue the commit answers with, or the parsed params. */
export function proposal(params: any) {
  const parsed = ArkivProposeFactParamsSchema.safeParse(params);
  if (parsed.success) return parsed.data;
  const issue = parsed.error.issues[0];
  return [issue.path.join("."), issue.message];
}

export const merchant = (raw: string | null) => [
  merchantKey(raw),
  merchantLabel(raw),
  isPaymentText(merchantKey(raw)),
];

/** The builder's reads by table: the first read of `transactions` is the matched ones, the second the booked. */
function supabaseOf(rows: Record<string, any[]>): any {
  const query = (data: any[], single: boolean): any =>
    new Proxy(
      {},
      {
        get: (_, name) => {
          if (name === "then")
            return (resolve: (value: unknown) => void) =>
              resolve({ data: single ? (data[0] ?? null) : data, error: null });
          if (name === "maybeSingle") return () => query(data, true);
          if (name === "in")
            return (column: string, values: string[]) =>
              query(
                column === "id"
                  ? data.filter((row) => values.includes(row.id))
                  : data,
                single,
              );
          if (name === "range")
            return (from: number, to: number) =>
              query(data.slice(from, to + 1), single);
          return () => query(data, single);
        },
      },
    );
  const tables: Record<string, string[]> = {
    companies: ["company"],
    chart_of_accounts: ["accounts"],
    journal_entry_lines: ["lines"],
    transactions: ["transactions", "booked_transactions"],
    agreement_obligations: ["obligations"],
    counterparty_aliases: ["aliases"],
    company_facts: ["facts"],
    document_attachments: ["documents"],
    salary_run_employees: ["run_employees"],
    arkiv_findings: ["expected"],
  };
  const reads: Record<string, number> = {};
  return {
    from: (table: string) => {
      const sources = tables[table] ?? [table];
      reads[table] ??= 0;
      const source = sources[Math.min(reads[table], sources.length - 1)];
      reads[table] += 1;
      return query(
        source === "lines"
          ? rows.lines.map(({ entry_date, source_type, source_id, ...l }) => ({
              ...l,
              journal_entries: { entry_date, source_type, source_id },
            }))
          : rows[source],
        false,
      );
    },
  };
}

/** The graph without its instant, and the text of the subgraph two hops around each of `refs`. */
export async function graph(
  today: string,
  rows: Record<string, any[]>,
  refs: string[],
) {
  const { computed_at, ...drawn } = await buildCompanyGraph(
    supabaseOf(rows),
    "co-1",
    today,
  );
  const around = refs.map((ref) => {
    const found = neighbourhoodOf({ ...drawn, computed_at }, ref, 2);
    return (
      found && [
        found.capped,
        found.nodes.map((n) => n.ref),
        found.links.length,
        found.text,
      ]
    );
  });
  return { drawn, around };
}
