/**
 * Oracle for arkiv.api.02 part 2: the lint's checks and its autonomy ladder, the type filter of list_records and the map's
 * instructions. Recorded by record_arkiv_api02_part2.py.
 */

import {
  auditOneIn,
  autonomyLevel,
  tallyAudits,
} from "@/lib/arkiv/lint/autonomy";
import {
  accountingMethodFromText,
  agreementFindings,
  duplicateDocuments,
  EXPECTATION_RULES,
  expectedDocuments,
  type FindingDraft,
  fiscalYearStartMonth,
  momsPeriodFromText,
  settingsMismatches,
  stuckDocuments,
} from "@/lib/arkiv/lint/checks";
import { typesFor } from "@/lib/arkiv/list-records";
import { buildArkivMap } from "@/lib/arkiv/map";

const snake = ({ subjectKind, subjectId, ...draft }: FindingDraft) => ({
  ...draft,
  subject_kind: subjectKind,
  subject_id: subjectId,
});

export const rules = () => EXPECTATION_RULES;

export const wording = (text: string) => [
  momsPeriodFromText(text) ?? null,
  accountingMethodFromText(text) ?? null,
  fiscalYearStartMonth(text) ?? null,
];

export const mismatches = (facts: any[], settings: any) =>
  settingsMismatches(facts, settings).map(snake);

export const agreements = (rows: any[], today: string) =>
  agreementFindings(rows, today).map(snake);

export const documents = (contents: any[], jobs: any[]) => [
  duplicateDocuments(contents).map(snake),
  stuckDocuments(jobs).map(snake),
];

export const expected = (lines: any[], rows: any[], today: string) =>
  expectedDocuments(
    lines.map(([account_number, entry_date, debit, credit]) => ({
      account_number,
      entry_date,
      debit,
      credit,
    })),
    rows,
    today,
  ).map(snake);

export const autonomy = (activities: any[]) =>
  [...tallyAudits(activities)].map(([type, tally]) => [
    type,
    tally.audited,
    tally.changed,
    autonomyLevel(tally),
    auditOneIn(autonomyLevel(tally)),
  ]);

/** null for untyped and for no filter: the port tells them apart by the filter itself. */
export const types = (type: string) => typesFor(type) ?? null;

/** The map of a company with nothing in it. */
export function emptyMap(brain: boolean) {
  const query: any = new Proxy(
    {},
    {
      get: (_, name) =>
        name === "then"
          ? (resolve: (value: unknown) => void) =>
              resolve({ data: [], error: null, count: 0 })
          : name === "maybeSingle"
            ? () =>
                Promise.resolve({
                  data: { name: "Exempelbolaget AB", org_number: null },
                  error: null,
                })
            : () => query,
    },
  );
  return buildArkivMap({ from: () => query } as any, "co-1", { brain });
}
