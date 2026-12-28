/**
 * Oracle for scripts/reconcile-reports.ts (reports.script.01, record_reports_reconcile.py): the script itself, run whole, with
 * Accounted's report generators under it, over Accounted's report books in its in-memory ledger.
 *
 * The script reads argv, creates its own Supabase client and runs main() when it is loaded, so each call hands it a client in place
 * of @supabase/supabase-js and loads it afresh.
 */
import "./vitest_stand_in";
import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import Module, { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { isEntityType, resultClosingAccounts } from "@/lib/company/entity-type";

type Row = Record<string, any>;

let client: unknown;
const loader = Module as unknown as {
  _load: (request: string, ...rest: unknown[]) => unknown;
};
const load = loader._load;
loader._load = (request, ...rest) => {
  if (request === "@supabase/supabase-js")
    return { createClient: () => client };
  if (request === "dotenv") return { config: () => ({}) };
  return load.call(Module, request, ...rest);
};

const require = createRequire(import.meta.url);
const accounted = (path: string) => require(resolve(process.cwd(), path));
const { createLedgerFakeDb } = accounted("tests/ledger-fake-db.ts");
const { reportBooks } = accounted("tests/fixtures/report-books.ts");

const SCRIPT = resolve(process.cwd(), "scripts/reconcile-reports.ts");

/** One run of the script over the results already in --out; `answer` reads what it leaves there. */
async function run<T>(
  args: string[],
  files: Record<string, string>,
  answer: (file: (name: string) => string) => T,
): Promise<T> {
  const out = mkdtempSync(join(tmpdir(), "reconcile-"));
  mkdirSync(join(out, "companies"));
  for (const [name, content] of Object.entries(files))
    writeFileSync(join(out, "companies", name), content);
  const { argv, exit } = process;
  const { log, error } = console;
  const errors: string[] = [];
  let exited = false;
  process.env.NEXT_PUBLIC_SUPABASE_URL = "http://oracle";
  process.env.SUPABASE_SERVICE_ROLE_KEY = "oracle";
  process.argv = ["node", SCRIPT, "--out", out, "--concurrency", "1", ...args];
  process.exit = (() => {
    exited = true;
  }) as never;
  console.log = () => undefined;
  console.error = (...line: unknown[]) => void errors.push(line.join(" "));
  try {
    delete require.cache[SCRIPT];
    require(SCRIPT);
    // main() is not exported; summary.md is the last file it writes.
    while (!existsSync(join(out, "summary.md"))) {
      if (exited) throw new Error(`the script failed: ${errors.join("\n")}`);
      await new Promise((r) => setTimeout(r, 2));
    }
    return answer((name) => readFileSync(join(out, name), "utf8"));
  } finally {
    process.argv = argv;
    process.exit = exit;
    console.log = log;
    console.error = error;
    rmSync(out, { recursive: true });
  }
}

const counted = (e: Row) => ["posted", "reversed"].includes(e.status);
const byId = (a: Row, b: Row) => (a.id < b.id ? -1 : 1);

/** The report RPCs the in-memory ledger leaves out or simplifies, over its rows. */
function rpcs(tables: Record<string, Row[]>): Record<string, (a: Row) => any> {
  const { journal_entries, journal_entry_lines, fiscal_periods } = tables;
  const entries = journal_entries as Row[];
  const linesOf = (e: Row) =>
    (journal_entry_lines as Row[]).filter((l) => l.journal_entry_id === e.id);
  const net = (lines: Row[]) =>
    lines.reduce(
      (sum, l) => sum + Math.round((l.debit_amount - l.credit_amount) * 100),
      0,
    ) / 100;
  const answers: Record<string, (a: Row) => any> = {
    get_ledger_line_counts: (args) => {
      const counts = new Map<string, number>();
      for (const l of answers.get_general_ledger_lines?.(args) ?? [])
        counts.set(l.account_number, (counts.get(l.account_number) ?? 0) + 1);
      return [...counts].map(([account_number, line_count]) => ({
        account_number,
        line_count,
      }));
    },
    get_general_ledger_lines: (args) =>
      entries
        .filter(
          (e) =>
            counted(e) &&
            e.fiscal_period_id === args.p_fiscal_period_id &&
            e.id !== args.p_exclude_entry_id,
        )
        .flatMap((e) =>
          linesOf(e).map((l) => ({
            ...e,
            ...l,
            line_id: l.id,
            order: `${l.account_number}|${e.entry_date}|${String(e.voucher_number).padStart(6, "0")}|${l.id}`,
          })),
        )
        .sort((a, b) => (a.order < b.order ? -1 : 1)),
    latest_posted_vouchers: () => [],
    /** compute_prior_opening_balances over prior_opening_balance_lines (accounted_public_schema.sql). */
    compute_prior_opening_balances: (args) => {
      const start: string = args.p_period_start;
      const isIb = (e: Row) =>
        e.source_type === "opening_balance" &&
        e.entry_date ===
          (fiscal_periods as Row[]).find((p) => p.id === e.fiscal_period_id)
            ?.period_start;
      const before = entries.filter(
        (e) => e.status === "posted" && e.entry_date < start,
      );
      const balances = (e: Row) =>
        linesOf(e)
          .filter((l) => /^[12]/.test(l.account_number))
          .map((l) => ({ ...l, date: e.entry_date, entry: e.id }));
      const history = before
        .filter((e) => e.source_type !== "storno" && !isIb(e))
        .flatMap(balances);
      const form = tables.companies?.[0]?.entity_type;
      const closing = isEntityType(form)
        ? resultClosingAccounts(form).closing
        : null;
      const activity: Row[] = [...history];
      let previousEnd = "";
      for (const { period_end } of (fiscal_periods as Row[]).filter(
        (p) => p.period_end < start,
      )) {
        const left = net(
          history.filter((l) => l.date > previousEnd && l.date <= period_end),
        );
        if (left !== 0 && closing)
          activity.push({
            account_number: closing,
            debit_amount: Math.max(-left, 0),
            credit_amount: Math.max(left, 0),
            date: period_end,
          });
        previousEnd = period_end;
      }
      const earliest = new Map<string, string>();
      const ibs = before
        .filter(isIb)
        .sort((a, b) =>
          a.entry_date !== b.entry_date
            ? a.entry_date < b.entry_date
              ? -1
              : 1
            : byId(a, b),
        );
      const opening = ibs.flatMap(balances).filter((l) => {
        const first = earliest.get(l.account_number) ?? l.entry;
        earliest.set(l.account_number, first);
        return (
          first === l.entry &&
          !activity.some(
            (h) => h.account_number === l.account_number && h.date < l.date,
          )
        );
      });
      return sums([...opening, ...activity]);
    },
    /** What the declaration leaves out is the scenario's word (`shaped`, `countedIb`); the port's side asks its own SQL. */
    get_vat_declaration_totals: (args) => {
      const cutoffs = (tables.kontantmetod_cutoff_entries ?? []).map(
        (k) => k.journal_entry_id,
      );
      const roots = new Set(
        entries
          .filter(
            (e) =>
              e.source_type === "opening_balance" &&
              !linesOf(e).some((l) => /^[3-8]/.test(l.account_number)),
          )
          .map((e) => e.id),
      );
      const rootOf = (e: Row | undefined): string | undefined =>
        !e || roots.has(e.id)
          ? e?.id
          : e.reverses_id
            ? rootOf(entries.find((x) => x.id === e.reverses_id))
            : undefined;
      const period = entries.filter(
        (e) =>
          counted(e) &&
          e.entry_date >= args.p_start &&
          e.entry_date <= args.p_end,
      );
      const isCounted = (id: string) => ORACLE.countedIb.includes(id);
      const measured = new Set(args.p_accounts);
      return {
        totals: sums(
          period
            .filter((e) => {
              const root = rootOf(e);
              if (root) return isCounted(root);
              return (
                e.source_type !== "vat_settlement" &&
                !ORACLE.shaped.includes(e.id) &&
                !cutoffs.includes(e.id) &&
                !(
                  e.status === "posted" &&
                  (fiscal_periods as Row[]).some(
                    (p) => p.closing_entry_id === e.id,
                  )
                )
              );
            })
            .flatMap(linesOf)
            .filter((l) => measured.has(l.account_number)),
        ),
        settlement_shaped_entries: period.filter((e) =>
          ORACLE.shaped.includes(e.id),
        ),
        source_type_counts: {},
        counted_opening_balances: period.filter((e) => isCounted(e.id)),
      };
    },
  };
  return answers;
}

function sums(lines: Row[]): Row[] {
  const accounts = new Map<string, Row>();
  const add = (a: number, b: number) =>
    (Math.round(a * 100) + Math.round(b * 100)) / 100;
  for (const l of lines) {
    const sum = accounts.get(l.account_number) ?? {
      account_number: l.account_number,
      debit: 0,
      credit: 0,
    };
    sum.debit = add(sum.debit, l.debit_amount);
    sum.credit = add(sum.credit, l.credit_amount);
    accounts.set(l.account_number, sum);
  }
  return [...accounts.values()].sort((a, b) =>
    a.account_number < b.account_number ? -1 : 1,
  );
}

const ORACLE: { shaped: string[]; countedIb: string[] } = {
  shaped: [],
  countedIb: [],
};

/** Reads answer the columns they name, and a count when they ask for one. */
function projecting(db: Row, answers: Record<string, (a: Row) => any>) {
  const from = (table: string) => {
    const builder = db.from(table);
    builder.select = (columns: string, options?: Row) => {
      const names = columns.split(",").map((c) => c.trim());
      const pick = (row: Row) =>
        columns.includes("*") || columns.includes("(")
          ? row
          : Object.fromEntries(names.map((n) => [n, row[n] ?? null]));
      const { then } = builder;
      // biome-ignore lint/suspicious/noThenProperty: a PostgREST builder is a thenable
      builder.then = (resolved: any, rejected: any) =>
        then(
          (result: Row) =>
            resolved({
              ...result,
              ...(options?.count ? { count: result.data.length } : {}),
              data: Array.isArray(result.data)
                ? result.data.map(pick)
                : result.data && pick(result.data),
            }),
          rejected,
        );
      return builder;
    };
    return builder;
  };
  const rpc = (name: string, args: Row) =>
    answers[name]
      ? Promise.resolve({ data: answers[name](args), error: null })
      : db.rpc(name, args);
  return { from, rpc };
}

/** One company's books, changed as the scenario says, and the JSON file the script writes for it. */
export async function company(scenario: Row) {
  const tables: Record<string, Row[]> = reportBooks(scenario.form);
  const [{ id: companyId }] = tables.companies as [Row];
  Object.assign(tables.companies?.[0] as Row, {
    name: 'Bolaget "Åre", AB',
    org_number: "5566778899",
    archived_at: null,
  });
  Object.assign(tables.company_settings?.[0] as Row, {
    moms_period: scenario.momsPeriod ?? null,
    vat_registered: scenario.momsPeriod !== undefined,
    accounting_method: "accrual",
    is_sandbox: false,
  });
  let entries = tables.journal_entries as Row[];
  for (const e of entries)
    Object.assign(e, {
      created_at: e.created_at.replace("Z", "+00:00"),
      created_via: "manual",
      import_batch_id: null,
      source_ordinal: null,
      source_content_hash: null,
    });
  let lines = tables.journal_entry_lines as Row[];
  for (const [n, added] of (scenario.entries ?? []).entries()) {
    const { lines: addedLines, ...columns } = added;
    entries.push({
      ...entries[1],
      id: `je-x${n}`,
      voucher_number: 9000 + n,
      fiscal_period_id: `fp-${columns.entry_date.slice(0, 4)}`,
      created_at: "2023-01-02T12:00:00+00:00",
      ...columns,
    });
    for (const [k, [account, debit, credit]] of addedLines.entries())
      lines.push({
        ...lines[0],
        id: `jl-x${n}-${k}`,
        journal_entry_id: `je-x${n}`,
        account_number: account,
        debit_amount: debit,
        credit_amount: credit,
      });
  }
  for (const [table, id, columns] of scenario.set ?? [])
    Object.assign(tables[table]?.find((row) => row.id === id) as Row, columns);
  const removed: string[] = scenario.remove ?? [];
  entries = entries.filter((e) => !removed.includes(e.id));
  lines = lines.filter((l) => !removed.includes(l.journal_entry_id));
  for (const [account, account_class] of scenario.chart ?? [])
    tables.chart_of_accounts?.push({
      ...tables.chart_of_accounts[0],
      id: `acc-${account}`,
      account_number: account,
      account_name: `Konto ${account}`,
      account_class,
    });
  Object.assign(tables, {
    journal_entries: entries,
    journal_entry_lines: lines,
    kontantmetod_cutoff_entries: (scenario.cutoffReversals ?? []).map(
      (journal_entry_id: string, n: number) => ({
        id: `kc-${n}`,
        company_id: companyId,
        kind: "receivable_reversal",
        journal_entry_id,
      }),
    ),
    company_migration_resets: [],
  });
  Object.assign(ORACLE, {
    shaped: scenario.shaped ?? [],
    countedIb: scenario.countedIb ?? [],
  });
  const db = createLedgerFakeDb({ companyId, tables });
  client = projecting(db.supabase, rpcs(tables));
  const json = await run([], {}, (file) => file(`companies/${companyId}.json`));
  const stored = [
    "fiscal_periods",
    "chart_of_accounts",
    "journal_entries",
    "journal_entry_lines",
    "kontantmetod_cutoff_entries",
  ];
  return {
    tables: Object.fromEntries(stored.map((name) => [name, tables[name]])),
    json: json.replace(/"ms":\d+,"requests":\d+\}$/, '"ms":0,"requests":0}'),
  };
}

/** --summarize-only over these company results: the two files it writes. */
export async function summary(results: Record<string, string>) {
  return run(["--summarize-only"], results, (file) => ({
    findings: file("findings.csv"),
    summary: file("summary.md"),
  }));
}
