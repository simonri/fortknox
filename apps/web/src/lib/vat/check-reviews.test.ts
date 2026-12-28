import { readFileSync } from "node:fs";
import path from "node:path";
import { gunzipSync } from "node:zlib";
import { describe, expect, it } from "vitest";
import type { VatDeclarationCheck } from "@/lib/reports/vat-declaration-checks";
import {
  applyVatCheckReviews,
  isReviewableVatCheck,
  unreviewedVatChecks,
  type VatCheckGapInput,
  type VatCheckReview,
  type VatCheckReviewInputs,
  vatCheckFingerprint,
} from "./check-reviews";

/**
 * The web copy against the Node recording the API's port is held to (services/api/src/api/tests/vat/
 * test_check_reviews.py has Accounted's 14 cases): the browser sends the fingerprint the server recomputes, so the
 * two may not differ on any finding.
 */
interface Recorded {
  args: [VatCheckReviewInputs["declaration"], VatCheckGapInput[] | null];
  result: {
    checks: VatDeclarationCheck[];
    fingerprints: string[];
    reviewable: boolean[];
  };
}

const { cases } = JSON.parse(
  gunzipSync(
    readFileSync(
      path.resolve(
        __dirname,
        "../../../../../services/api/src/api/tests/parity/vat/review_findings.expected.json.gz",
      ),
    ),
  ).toString("utf8"),
  // The recorder's tag for a field the declaration left out.
  (_key, value) => (value?.$undefined ? undefined : value),
) as { cases: Recorded[] };

const reviewOf = (code: string, fingerprint: string): VatCheckReview => ({
  check_code: code,
  fingerprint,
  reviewed_at: "2026-10-05T08:00:00Z",
  reviewed_by: "u1",
  note: "Basbeloppet är bokat i A61",
  source: "web",
});

describe("check reviews in the browser", () => {
  it("computes the recorded fingerprint and verdict of every finding", () => {
    expect(cases.length).toBeGreaterThan(600);
    for (const { args, result } of cases) {
      const inputs = { declaration: args[0], gaps: args[1] };
      expect(result.checks.map((c) => vatCheckFingerprint(c, inputs))).toEqual(
        result.fingerprints,
      );
      expect(result.checks.map((c) => isReviewableVatCheck(c, inputs))).toEqual(
        result.reviewable,
      );
    }
  });

  it("marks a reviewable finding whose figures stand, and no other", () => {
    const { args, result } = cases[0] as Recorded;
    const inputs = { declaration: args[0], gaps: args[1] };
    const [code, fingerprint] = [
      result.checks[0]?.code as string,
      result.fingerprints[0] as string,
    ];
    const marked = applyVatCheckReviews(
      result.checks,
      [reviewOf(code, fingerprint)],
      inputs,
    );
    expect(marked[0]?.review).toEqual({
      reviewed_at: "2026-10-05T08:00:00Z",
      reviewed_by: "u1",
      reviewed_by_label: null,
      note: "Basbeloppet är bokat i A61",
      source: "web",
    });
    expect(unreviewedVatChecks(marked)).toEqual(result.checks.slice(1));

    const moved = applyVatCheckReviews(
      result.checks,
      [reviewOf(code, "v1:0000000000000000")],
      inputs,
    );
    expect(moved).toEqual(result.checks);

    const blocking = result.checks.map((c) => ({
      ...c,
      status: "ERROR" as const,
    }));
    expect(
      applyVatCheckReviews(blocking, [reviewOf(code, fingerprint)], inputs),
    ).toEqual(blocking);
  });
});
