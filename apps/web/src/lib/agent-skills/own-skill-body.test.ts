import { describe, expect, it } from "vitest";
import { editedFlowBody, ownItemText, ownSkillSteps } from "./own-skill-body";

// Port of src/lib/agent-skills/__tests__/own-skill-body.test.ts for what "Redigera" does with a saved body. The cases of
// buildOwnSkill and OWN_SKILL_COPY are services/api/src/api/tests/agent/test_own_skill_body.py, which pins BUILT too.

const DESCRIPTION = "Varje månad går Claude igenom leverantörsfakturorna.";
/** A flow as the API builds it from what an AI wrote (build_own_skill). */
const BUILT = `# Månadens leverantörsfakturor

Företagets egna instruktioner.

## Uppgift

${DESCRIPTION}

## Steg

1. Hämta fakturorna.
2. Kolla momsen.

## Regler

- Flagga fel moms.
- Inget bokförs utan att användaren godkänt det.
- Rör aldrig låsta eller stängda perioder.

## Så beskrev användaren det

Gå igenom fakturorna varje månad.

- Alla leverantörer? Bara återkommande.
- Tillagt: Hyran kommer den 25:e.
`;

describe("ownSkillSteps", () => {
  it("reads the numbered steps back out of a built body", () => {
    expect(ownSkillSteps(BUILT)).toEqual([
      "Hämta fakturorna.",
      "Kolla momsen.",
    ]);
  });

  it("returns nothing for a body without a numbered list", () => {
    expect(ownSkillSteps("# Namn\n\n- En regel.")).toEqual([]);
  });
});

describe("editedFlowBody", () => {
  // The shape Skriv själv saves (CreateItem.tsx body()).
  const written =
    "# Påminn om fakturor\n\nPåminner om obetalda fakturor\n\n## Steg\n\n1. Hämta fakturorna\n2. Välj de sena\n";
  const edit = {
    name: "Påminn om kundfakturor",
    description: "Påminner efter 14 dagar",
    previousDescription: "Påminner om obetalda fakturor",
    steps: [
      "Hämta kundfakturorna",
      "Välj de som är 14 dagar sena",
      "Föreslå en påminnelse",
    ],
    stepsHeading: "Steg",
  };

  it("rewrites the name, the description and the steps of a hand-written flow", () => {
    expect(editedFlowBody(written, edit)).toBe(
      "# Påminn om kundfakturor\n\nPåminner efter 14 dagar\n\n## Steg\n\n1. Hämta kundfakturorna\n2. Välj de som är 14 dagar sena\n3. Föreslå en påminnelse\n",
    );
  });

  it("keeps what the form does not show: the rules and what the user said in an AI-written flow", () => {
    const next = editedFlowBody(BUILT, {
      ...edit,
      previousDescription: DESCRIPTION,
    });
    expect(ownSkillSteps(next)).toEqual(edit.steps);
    expect(next.startsWith("# Påminn om kundfakturor\n")).toBe(true);
    expect(next).toContain("## Uppgift\n\nPåminner efter 14 dagar\n");
    expect(next).toContain("## Regler\n\n- Flagga fel moms.");
    expect(next).toContain("- Alla leverantörer? Bara återkommande.");
    expect(next).not.toContain(DESCRIPTION);
    // Nothing the Markdown validator refuses (api.agent.skills.validation).
    expect(next).not.toMatch(/[<{}]/);
  });

  it("reads back the same steps it wrote, with fewer steps than before", () => {
    const next = editedFlowBody(written, { ...edit, steps: ["Bara ett steg"] });
    expect(ownSkillSteps(next)).toEqual(["Bara ett steg"]);
    expect(next).not.toMatch(/\n{3,}/);
  });

  it("adds a steps section and a heading to a body that had neither", () => {
    expect(
      editedFlowBody("Gör så här.", { ...edit, previousDescription: "" }),
    ).toBe(
      "# Påminn om kundfakturor\n\nGör så här.\n\n## Steg\n\n1. Hämta kundfakturorna\n2. Välj de som är 14 dagar sena\n3. Föreslå en påminnelse\n",
    );
  });

  it("leaves the text alone when the old description is not in it", () => {
    expect(
      editedFlowBody(written, { ...edit, previousDescription: "Något annat" }),
    ).toContain("\n\nPåminner om obetalda fakturor\n\n");
  });
});

describe("ownItemText", () => {
  it("drops the heading and the description Skriv själv puts above the text", () => {
    expect(
      ownItemText(
        "# Representation\n\nSå bokför vi representation\n\nMoms dras på högst 300 kr.\n\n- Källa: ML\n",
        "Så bokför vi representation",
      ),
    ).toBe("Moms dras på högst 300 kr.\n\n- Källa: ML");
  });

  it("round-trips what Skriv själv saves", () => {
    const text =
      "## Konton\n\n3001 och 3041 räknas.\n\nMarginalen läses per månad.";
    expect(
      ownItemText(
        `# Bruttomarginal\n\nMarginal per månad\n\n${text}\n`,
        "Marginal per månad",
      ),
    ).toBe(text);
  });

  it("keeps a first paragraph that is not the description, and a body without a heading", () => {
    expect(ownItemText("# Namn\n\nEn annan rad\n\nText", "Beskrivning")).toBe(
      "En annan rad\n\nText",
    );
    expect(ownItemText("Bara text", "Beskrivning")).toBe("Bara text");
    expect(ownItemText("\n\n", "Beskrivning")).toBe("");
  });
});
