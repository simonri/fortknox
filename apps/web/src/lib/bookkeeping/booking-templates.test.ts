/**
 * Pins the web copies of the booking-template catalogue and the helpers the transactions page runs in the browser
 * (booking-templates.ts, counterparty-templates.ts' normalization, category-mapping.ts, proposal-lines.ts) to the
 * same Node recordings the API's ports are held to (services/api/src/api/tests/parity/bookkeeping/
 * test_parity_booking_templates.py and test_parity_counterparty_templates.py). Both sides replay one fixture, key
 * for key, so the browser catalogue and the Python catalogue cannot drift apart (banking.web.02).
 */
import fs from "node:fs";
import path from "node:path";
import zlib from "node:zlib";
import { describe, expect, it } from "vitest";
import {
  BOOKING_TEMPLATES,
  buildMappingResultFromTemplate,
  findMatchingTemplates,
  getAdvancedTemplates,
  getCommonTemplates,
  getTemplateById,
  getTemplateGroups,
  getTemplatesByGroup,
  getTemplatesByMcc,
  searchTemplates,
  stripBankNoise,
  validateTemplateForEntity,
} from "./booking-templates";
import {
  buildMappingResultFromCategory,
  getDefaultAccountForCategory,
  getDefaultVatTreatmentForCategory,
  getExpenseAccountForCategory,
} from "./category-mapping";
import {
  formatCounterpartyName,
  legacyTemplateDirection,
  normalizeCounterpartyName,
  patternDirection,
  stripTrailingNoiseTokens,
} from "./counterparty-templates";
import { computeProposalLines } from "./proposal-lines";

const FIXTURES = path.resolve(
  __dirname,
  "../../../../../services/api/src/api/tests/parity/bookkeeping",
);

interface Recording {
  export: string;
  cases: { args: unknown[]; result: unknown }[];
}

function load(name: string): Recording {
  const raw = zlib.gunzipSync(
    fs.readFileSync(path.join(FIXTURES, `${name}.expected.json.gz`)),
  );
  return JSON.parse(raw.toString("utf8")) as Recording;
}

const THROWS = Symbol("throws");

interface Throws {
  [THROWS]: true;
  message: string;
}

/**
 * The recorder's tags (docs/port/tools/parity/run.mjs, decoded alike by the API's parity conftest): `$undefined`,
 * `$num` (NaN, ±Infinity, -0), `$date`, `$bigint`, `$decimal`, `$map`, `$set`, and `$throws` for a call that threw.
 */
function decode(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(decode);
  if (value && typeof value === "object") {
    const obj = value as Record<string, unknown>;
    const keys = Object.keys(obj);
    if (keys.length === 1) {
      const v = obj[keys[0]];
      switch (keys[0]) {
        case "$undefined":
          return undefined;
        case "$num":
        case "$decimal":
          return Number(v);
        case "$date":
          return new Date(v as string);
        case "$bigint":
          return BigInt(v as string);
        case "$map":
          return new Map(
            (v as [unknown, unknown][]).map(([k, x]) => [decode(k), decode(x)]),
          );
        case "$set":
          return new Set((v as unknown[]).map(decode));
        case "$throws":
          return {
            [THROWS]: true,
            message: (v as { message: string }).message,
          } satisfies Throws;
      }
    }
    return Object.fromEntries(
      Object.entries(obj).map(([k, v]) => [k, decode(v)]),
    );
  }
  return value;
}

/** Compare as JSON, the way the recording was written: an undefined key is the same as a missing one. */
function json(value: unknown): unknown {
  return value === undefined ? undefined : JSON.parse(JSON.stringify(value));
}

function guarded(fn: () => unknown): unknown {
  try {
    return fn();
  } catch (err) {
    return { error: err instanceof Error ? err.message : String(err) };
  }
}

function replay(
  name: string,
  fn: (...args: never[]) => unknown,
  settle: (actual: unknown, expected: unknown) => unknown = (actual) => actual,
): void {
  const rec = load(name);
  expect(rec.cases.length).toBeGreaterThan(0);
  for (const [i, c] of rec.cases.entries()) {
    const where = `${name} case ${i}: ${JSON.stringify(c.args)}`;
    const args = decode(c.args) as never[];
    const want = decode(c.result);
    if (want && typeof want === "object" && THROWS in want) {
      expect(() => fn(...args), where).toThrow((want as Throws).message);
      continue;
    }
    let result: unknown;
    try {
      result = fn(...args);
    } catch (err) {
      throw new Error(`${where} threw: ${String(err)}`);
    }
    const expected = json(want);
    const actual = settle(json(result), expected);
    if (JSON.stringify(actual) !== JSON.stringify(expected)) {
      expect(actual, where).toEqual(expected);
    }
  }
}

const ids = (templates: readonly { id: string }[]) =>
  templates.map((t) => t.id);

describe("booking-templates.ts web copy against the API's recording", () => {
  it("the catalogue matches key for key", () => {
    const [recorded] = load("booking_templates_catalogue").cases;
    const expected = json(decode(recorded.result)) as { id: string }[];
    const actual = json(BOOKING_TEMPLATES) as { id: string }[];
    expect(ids(actual)).toEqual(ids(expected));
    for (const [i, template] of expected.entries()) {
      expect(actual[i], template.id).toEqual(template);
    }
  });

  it("groups, lookups, search and curated lists", () => {
    replay("booking_templates_groups", () =>
      getTemplateGroups().map((g) => ({ ...g, templates: ids(g.templates) })),
    );
    replay("booking_templates_by_group", (group: never) =>
      ids(getTemplatesByGroup(group)),
    );
    replay("booking_templates_by_mcc", (mcc: never) =>
      ids(getTemplatesByMcc(mcc)),
    );
    replay(
      "booking_templates_by_id",
      (id: never) => getTemplateById(id)?.id ?? null,
    );
    replay("booking_templates_search", (q: never, form: never) =>
      ids(searchTemplates(q, form)),
    );
    replay("booking_templates_common", (form: never, d: never) =>
      ids(getCommonTemplates(form, d)),
    );
    replay("booking_templates_advanced", (form: never, d: never) =>
      ids(getAdvancedTemplates(form, d)),
    );
    replay("booking_templates_validate", (id: never, form: never) => {
      const t = getTemplateById(id);
      if (!t) throw new Error(`no template ${id}`);
      return validateTemplateForEntity(t, form);
    });
  });

  it("matching, bank noise and the mapping result", () => {
    replay("booking_templates_match", (tx: never, form: never) =>
      findMatchingTemplates(tx, form).map((m) => ({
        id: m.template.id,
        confidence: m.confidence,
      })),
    );
    replay("booking_templates_strip_bank_noise", stripBankNoise as never);
    replay(
      "booking_templates_mapping",
      (
        id: never,
        overrides: never,
        tx: never,
        form: never,
        registered: never,
      ) => {
        const t = getTemplateById(id);
        if (!t) throw new Error(`no template ${id}`);
        return buildMappingResultFromTemplate(
          { ...t, ...(overrides as object) },
          tx,
          form,
          registered,
        );
      },
    );
  });
});

describe("counterparty-templates.ts web copy against the API's recording", () => {
  it("normalization, formatting and directions", () => {
    replay("counterparty_normalize_name", normalizeCounterpartyName as never);
    replay(
      "counterparty_strip_trailing_noise",
      stripTrailingNoiseTokens as never,
    );
    replay("counterparty_format_name", formatCounterpartyName as never);
    replay("counterparty_legacy_direction", legacyTemplateDirection as never);
    replay("counterparty_pattern_direction", patternDirection as never);
  });
});

describe("category-mapping.ts web copy against the API's recording", () => {
  it("category defaults", () => {
    replay(
      "category_mapping_default_account",
      getDefaultAccountForCategory as never,
    );
    replay(
      "category_mapping_expense_account",
      getExpenseAccountForCategory as never,
    );
    replay(
      "category_mapping_default_vat_treatment",
      getDefaultVatTreatmentForCategory as never,
    );
  });

  it("buildMappingResultFromCategory", () => {
    replay("category_mapping_build", (...args: never[]) =>
      guarded(() =>
        (
          buildMappingResultFromCategory as unknown as (
            ...a: never[]
          ) => unknown
        )(...args),
      ),
    );
  });
});

/**
 * vat-entries.ts is at f55bc8614 (parties.delta.03) and rounds fiktiv moms with roundOre, the recording is at
 * b0b481b9d and has the float rounding: a half öre may sit one öre apart on 264x and 26x4, nowhere else. Goes with
 * the recording when port/bookkeeping's proposal-lines.ts lands.
 */
function halfOreFiktivMoms(actual: unknown, expected: unknown): unknown {
  if (!Array.isArray(actual) || !Array.isArray(expected)) return actual;
  return actual.map((line, i) => {
    const want = expected[i];
    const oneOre =
      want?.account === line.account &&
      /^(264[57]|26[123]4)$/.test(line.account) &&
      Math.round(Math.abs(want.amount - line.amount) * 100) === 1;
    return oneOre ? { ...line, amount: want.amount } : line;
  });
}

describe("proposal-lines.ts web copy against the API's recording", () => {
  it("computeProposalLines", () => {
    // The oracle (docs/port/tools/parity/bookkeeping_api07_oracle.ts proposalLines) drops null keys first.
    replay(
      "proposal_lines",
      (input: never) =>
        computeProposalLines(
          Object.fromEntries(
            Object.entries(input as object).filter(([, v]) => v !== null),
          ) as never,
        ),
      halfOreFiktivMoms,
    );
  });
});
