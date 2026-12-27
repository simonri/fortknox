/**
 * Oracle for closing.api.02 (part 1): buildArsredovisningReport (src/lib/bokslut/arsredovisning/build-data.ts) over a
 * whole set of books, and for K3 the disclosure matrix read with what the report hands it. The tables come from the case
 * through a query builder that filters its rows, the services from closing_build_data_stand_in.ts (a module.registerHooks
 * resolve hook, installed before build-data.ts loads). Recorded by docs/port/tools/parity/record_closing_api02.py.
 */

import { registerHooks } from "node:module";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";

type Row = Record<string, any>;

const STAND_IN = pathToFileURL(
  resolve(__dirname, "closing_build_data_stand_in.ts"),
).href;

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (
      /\/(reports\/trial-balance|reports\/kassaflodesanalys|assets\/asset-service|commitments\/disclosures)$/.test(
        specifier,
      ) &&
      /\/arsredovisning\/build-data\.ts$/.test(context.parentURL ?? "")
    ) {
      return { url: STAND_IN, shortCircuit: true };
    }
    return nextResolve(specifier, context);
  },
});

let loaded: Promise<
  [
    typeof import("@/lib/bokslut/arsredovisning/build-data"),
    typeof import("@/lib/bokslut/arsredovisning/disclosures"),
  ]
>;

/** A query on the case's rows: the filters used by the reads, paging, and the three ways an answer is taken. */
function query(rows: Row[]): any {
  const answer = (data: unknown) => Promise.resolve({ data, error: null });
  const builder: Row = {
    select: () => builder,
    order: () => builder,
    or: () => builder,
    eq: (column: string, value: unknown) =>
      query(rows.filter((row) => !(column in row) || row[column] === value)),
    in: (column: string, values: unknown[]) =>
      query(rows.filter((row) => values.includes(row[column]))),
    not: (column: string) => query(rows.filter((row) => row[column] !== null)),
    range: (from: number, to: number) => query(rows.slice(from, to + 1)),
    single: () =>
      Promise.resolve(
        rows[0]
          ? { data: rows[0], error: null }
          : { data: null, error: { message: "none" } },
      ),
    maybeSingle: () => answer(rows[0] ?? null),
    // biome-ignore lint/suspicious/noThenProperty: a Supabase query is awaited as it stands
    then: (resolved: any, rejected: any) =>
      answer(rows).then(resolved, rejected),
  };
  return builder;
}

const load = () =>
  (loaded ??= Promise.all([
    import("@/lib/bokslut/arsredovisning/build-data"),
    import("@/lib/bokslut/arsredovisning/disclosures"),
  ]));

/** Every requirement of a company size as the editor shows it, for given facts and no answers. */
export async function disclosureMatrix(size: string, facts: Row) {
  const [, { evaluateDisclosures }] = await load();
  return evaluateDisclosures({
    framework: "k3",
    size,
    facts,
    answers: {},
    firstYear: "unknown",
  } as never);
}

export async function buildReport(books: Row) {
  (globalThis as Row).__closingBuildData = books;
  const [
    { buildArsredovisningReport },
    { evaluateDisclosures, disclosureIssues },
  ] = await load();
  const supabase = {
    from: (table: string) => query(books.tables[table] ?? []),
    rpc: async (_name: string, args: Row) => ({
      data: books.entries.filter(
        (entry: Row) =>
          entry.entry_date >= args.p_start &&
          entry.entry_date <= args.p_end &&
          entry.lines.some((line: Row) =>
            args.p_accounts.includes(line.account_number),
          ),
      ),
      error: null,
    }),
  };
  const build: any = await buildArsredovisningReport(
    supabase as never,
    "company",
    books.fiscal_period_id,
    books.overrides,
  );
  const result: Row = {
    data: build.data,
    comparison: build.statements.comparison,
    share_capital: build.shareCapital ?? null,
    framework_source: build.frameworkSource,
    k3: build.k3 ?? null,
  };
  if (build.k3) {
    const evaluated = evaluateDisclosures({
      framework: "k3",
      size: books.size,
      facts: { ...build.k3.facts, publicCompany: books.public_company },
      answers: build.k3.answers,
      firstYear: books.first_year,
    } as never);
    // The texts that are the same for every report are in disclosureMatrix.
    result.evaluations = evaluated.map((e: Row) => ({
      id: e.id,
      applicability: e.applicability,
      status: e.status,
      content: e.content,
      message: e.message,
    }));
    result.issues = disclosureIssues(evaluated as never);
  }
  return result;
}
