/**
 * Oracle for salary.api.10's v1 worked-days request contract (lib/salary/worked-days.ts ApiWorkedDays*Schema): Zod's
 * full issue list for a body and the parsed data. Recorded by record_salary_api10.py; nothing here is Accounted code
 * beyond the expressions it quotes.
 */

import * as workedDays from "@/lib/salary/worked-days";

type AnySchema = {
  safeParse: (v: unknown) => {
    success: boolean;
    data?: unknown;
    error?: {
      issues: { code: string; path: (string | number)[]; message: string }[];
    };
  };
};

/** `workedDays[name].safeParse(JSON.parse(body))`: success, the parsed data as JSON text and every issue in order. */
export function apiWorkedDaysIssues(name: string, body: string): unknown {
  const schema = (workedDays as Record<string, unknown>)[name] as AnySchema;
  const result = schema.safeParse(JSON.parse(body));
  if (result.success)
    return {
      success: true,
      data: JSON.stringify(result.data ?? null),
      issues: [],
    };
  const issues = result.error!.issues.map((i) => ({
    code: i.code,
    path: i.path.map((p) => (typeof p === "number" ? p : String(p))),
    message: i.message,
  }));
  return { success: false, data: null, issues };
}
