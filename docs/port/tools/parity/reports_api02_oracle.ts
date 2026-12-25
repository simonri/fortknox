/** Oracle for the declaration files and documents of reports.api.02 (record_reports_api02.py). */
import type { SupabaseClient } from "@supabase/supabase-js";
import {
  balanceSheetToCsv,
  generalLedgerToCsv,
  incomeStatementToCsv,
  trialBalanceToCsv,
} from "@/lib/reports/archive-csv";
import {
  type ArchiveReadmeParams,
  buildArchiveReadme,
  buildDriveFolderReadme,
} from "@/lib/reports/archive-readme";
import {
  buildSystemdokumentation,
  type SystemdokumentationFacts,
} from "@/lib/reports/systemdokumentation";
import { generateBookedVacationSpec } from "@/lib/reports/vacation-liability";
import { buildESkdFile } from "@/lib/reports/vat-eskd-file";
import {
  buildFiledAmounts,
  buildManualFilingRows,
} from "@/lib/reports/vat-manual-filing";
import type { VatDeclarationRutor } from "@/types";

/** The filed amounts, the rows of the PDF and the eSKD file of one declaration. */
export function vatFiling(
  rutor: VatDeclarationRutor,
  options: { orgNumber: string; periodEnd: string },
) {
  let xml: string | { refused: string };
  try {
    xml = buildESkdFile(rutor, options);
  } catch (error) {
    xml = { refused: (error as Error).message };
  }
  return {
    filed: buildFiledAmounts(rutor),
    rows: buildManualFilingRows(rutor),
    xml,
  };
}

/** The report from the facts; `labels` arrives as an object. */
export function systemdokumentation(
  facts: Omit<SystemdokumentationFacts, "labels"> & {
    labels: Record<string, string>;
  },
) {
  return buildSystemdokumentation({
    ...facts,
    labels: new Map(Object.entries(facts.labels)),
  });
}

/** The booked specification over the rows of each table, as PostgREST answers them. */
export function vacationSpec(
  tables: Record<string, unknown[]>,
  asOfDate: string,
) {
  const client = {
    from(table: string) {
      const rows = tables[table] ?? [];
      const chain: object = new Proxy(
        {},
        {
          get(_target, method) {
            if (method === "then") {
              return (resolve: (answer: unknown) => void) =>
                resolve({ data: rows, error: null });
            }
            if (method === "maybeSingle") {
              return async () => ({ data: rows[0] ?? null, error: null });
            }
            return () => chain;
          },
        },
      );
      return chain;
    },
  } as unknown as SupabaseClient;
  return generateBookedVacationSpec(client, "company", asOfDate);
}

/** The readmes of the archive and the backup folder. */
export function archiveReadmes(params: ArchiveReadmeParams) {
  return {
    archive: buildArchiveReadme(params),
    folder: buildDriveFolderReadme(params),
  };
}

/** The archive's four CSV files over one set of figures. */
export function archiveCsv(report: never) {
  return {
    trialBalance: trialBalanceToCsv(report),
    incomeStatement: incomeStatementToCsv(report),
    balanceSheet: balanceSheetToCsv(report),
    generalLedger: generalLedgerToCsv(report),
  };
}
