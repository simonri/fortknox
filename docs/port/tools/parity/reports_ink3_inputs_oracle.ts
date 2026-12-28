/** Oracle for what a company may enter for the INK3 underlag and how its fields are grouped (reports.api.10, record_reports_ink3_inputs.py). */
import { resolveInk3FieldTable } from "@/lib/reports/ink3/field-table";
import {
  Ink3InputsBodySchema,
  validateInk3Overrides,
} from "@/lib/reports/ink3/inputs";
import { ink3Sections, ink3SignMark } from "@/lib/reports/ink3/presentation";

/** The body as the schema reads it, or its issues' paths and messages; and the field rules' issues on what it read. */
export function ink3Inputs(body: unknown) {
  const read = Ink3InputsBodySchema.safeParse(body);
  if (!read.success)
    return { issues: read.error.issues.map((i) => [i.path, i.message]) };
  const table = resolveInk3FieldTable("2026-12-31");
  return {
    body: read.data,
    problems: validateInk3Overrides(table, read.data.field_overrides),
  };
}

/** The codes of every section over the pinned table's own fields. */
export function ink3Layout() {
  const fields = resolveInk3FieldTable("2026-12-31").fields as never[];
  const s = ink3Sections(fields);
  const codes = (list: { code: string; sign: never }[]) =>
    list.map((f) => [f.code, ink3SignMark(f)]);
  return {
    assets: codes(s.assets as never),
    equity_liabilities: codes(s.equityLiabilities as never),
    income_statement: s.incomeStatement.map((r) => [
      r.ruta,
      r.sign,
      r.label,
      r.bokforing?.code ?? null,
      r.skattepliktig?.code ?? null,
    ]),
    results: codes(s.results as never),
    ink3s: codes(s.ink3s as never),
    suf_purposes: codes(s.sufPurposes as never),
    suf_property: codes(s.sufProperty as never),
    suf_amounts: codes(s.sufAmounts as never),
  };
}
