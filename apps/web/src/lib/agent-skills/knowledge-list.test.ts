// The catalogueKnowledge cases of src/lib/agent-skills/__tests__/knowledge-list.test.ts.
import { describe, expect, it } from "vitest";
import { catalogueKnowledge } from "./knowledge-list";

const CATALOGUE = [
  { id: "horizontal/swedish-vat", tier: "horizontal" },
  { id: "horizontal/swedish-payroll", tier: "horizontal" },
  { id: "modifier/holding-ab", tier: "modifier" },
  { id: "modifier/mixed-verksamhet", tier: "modifier" },
  { id: "vertical/konsult-it", tier: "vertical" },
  { id: "vertical/e-handel", tier: "vertical" },
  { id: "community/shared", tier: "community" },
  { id: "own/0d6f6f0e-0000-4000-8000-000000000001", tier: "own" },
] as const;

describe("catalogueKnowledge", () => {
  it("holds the product's own items and leaves out the community's and the company's own", () => {
    expect(catalogueKnowledge(CATALOGUE).map((o) => o.id)).toEqual([
      "horizontal/swedish-vat",
      "horizontal/swedish-payroll",
      "modifier/holding-ab",
      "modifier/mixed-verksamhet",
      "vertical/konsult-it",
      "vertical/e-handel",
    ]);
  });

  it("is empty for an empty catalogue", () => {
    expect(catalogueKnowledge([])).toEqual([]);
  });
});
