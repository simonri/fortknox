import { readFileSync } from "node:fs";
import path from "node:path";
import { gunzipSync } from "node:zlib";
import { expect, it } from "vitest";
import { ink3Sections, ink3SignMark } from "./presentation";
import type { Ink3Field } from "./types";

const API = path.resolve(__dirname, "../../../../../../services/api/src/api");

/** The screen's sections against the Node recording the API's PDF is held to (tests/parity/reports/ink3_layout). */
it("groups the pinned field table as Accounted does", () => {
  const { fields } = JSON.parse(
    readFileSync(
      path.join(API, "reports/ink3/field_table_2026P4.json"),
      "utf8",
    ),
  ) as { fields: Ink3Field[] };
  const recorded = JSON.parse(
    gunzipSync(
      readFileSync(
        path.join(API, "tests/parity/reports/ink3_layout.expected.json.gz"),
      ),
    ).toString("utf8"),
  );
  const sections = ink3Sections(fields);
  const codes = (list: Ink3Field[]) =>
    list.map((field) => [field.code, ink3SignMark(field)]);
  expect({
    assets: codes(sections.assets),
    equity_liabilities: codes(sections.equityLiabilities),
    income_statement: sections.incomeStatement.map((row) => [
      row.ruta,
      row.sign,
      row.label,
      row.bokforing?.code ?? null,
      row.skattepliktig?.code ?? null,
    ]),
    results: codes(sections.results),
    ink3s: codes(sections.ink3s),
    suf_purposes: codes(sections.sufPurposes),
    suf_property: codes(sections.sufProperty),
    suf_amounts: codes(sections.sufAmounts),
  }).toEqual(recorded.cases[0].result);
});
