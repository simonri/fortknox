import { describe, expect, it } from "vitest";
import {
  contentApplies,
  disclosureAnswersPatch,
  editableDisclosures,
  equityOverridesPatch,
  takesText,
} from "./editor-model";
import type { DisclosureEvaluation } from "./types";

// Accounted's src/lib/bokslut/arsredovisning/disclosures/__tests__/editor-model.test.ts. The matrix is evaluated by the
// API, so the evaluations are written out as it answers them for a smaller K3 company with empty books.

function evaluation(
  id: string,
  patch: Partial<DisclosureEvaluation>,
): DisclosureEvaluation {
  return {
    id,
    code: "AR-K3-TEST",
    title: id,
    concept: null,
    sources: ["K3"],
    placement: "note",
    producer: "typed",
    applicability: "ask",
    status: "missing",
    content: null,
    message: null,
    question: null,
    text_label: null,
    confirmation: null,
    choices: [],
    hint: null,
    existing: null,
    ...patch,
  };
}

const EVENTS = evaluation("not.handelser_efter_balansdagen", {});
const CONTRACTS = evaluation("pr.intakter_uppdrag", {
  applicability: "applies",
  choices: [
    { value: "successiv", label: "Successiv vinstavräkning", text: null },
    {
      value: "fardigstallande",
      label: "Färdigställandemetoden",
      text: "Färdigställandemetoden tillämpas.",
    },
  ],
});

describe("editableDisclosures", () => {
  it("shows the questions the books cannot answer, nothing met by a field of its own", () => {
    const ids = editableDisclosures([
      evaluation("fb.verksamhet", {
        applicability: "applies",
        status: "met",
        existing: "Verksamhetsbeskrivning (description)",
      }),
      evaluation("pr.varulager", {
        applicability: "not_applicable",
        status: "not_applicable",
      }),
      evaluation("pr.bidrag", { producer: "generated" }),
      EVENTS,
      evaluation("not.anlaggningstillgangar", {
        producer: "generated",
        applicability: "applies",
      }),
      evaluation("not.medelantal", {
        producer: "generated",
        applicability: "applies",
        status: "met",
        existing: "Noten Medelantal anställda (Löner eller angivet antal)",
      }),
    ]).map((e) => e.id);
    expect(ids).toEqual(["pr.bidrag", "not.handelser_efter_balansdagen"]);
  });
});

describe("contentApplies and takesText", () => {
  it("opens the text once the user says yes, or straight away when it applies", () => {
    expect(contentApplies(EVENTS, undefined)).toBe(false);
    expect(contentApplies(EVENTS, { applies: true })).toBe(true);
    expect(takesText(EVENTS, { applies: true })).toBe(true);
    expect(contentApplies(CONTRACTS, undefined)).toBe(true);
    expect(takesText(CONTRACTS, { choice: "fardigstallande" })).toBe(false);
    expect(takesText(CONTRACTS, { choice: "successiv" })).toBe(true);
  });

  it("takes no text for a requirement that is not typed", () => {
    expect(
      takesText(evaluation("pr.bidrag", { producer: "generated" }), {
        applies: true,
      }),
    ).toBe(false);
  });
});

describe("the save patches", () => {
  it("sends only changed answers and null for a cleared one", () => {
    expect(
      disclosureAnswersPatch(
        { "fb.agare": { applies: false }, "not.rattelse": { applies: false } },
        {
          "fb.agare": { applies: false },
          "not.rattelse": { text: "  " },
          "not.avvikelser": { applies: true, text: "Skäl" },
        },
      ),
    ).toEqual({
      "not.rattelse": null,
      "not.avvikelser": { applies: true, text: "Skäl" },
    });
  });

  it("sends only changed classifications", () => {
    expect(
      equityOverridesPatch(
        { a: "rattelse_av_fel", b: "utdelning" },
        { a: "rattelse_av_fel", b: undefined, c: "nyemission" },
      ),
    ).toEqual({ b: null, c: "nyemission" });
  });
});
