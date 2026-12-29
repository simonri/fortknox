/**
 * The shapes of Accounted's src/lib/formation/rules.ts that its form fields read. The checks themselves
 * (`checkAnswers`, `blockingIssues`) come with the flow that runs them in the browser (corporate.web.04); the API's
 * port is api.corporate.formation.rules.
 */
export const STEPS = ["company", "owners", "board", "details"] as const;
export type FormationStep = (typeof STEPS)[number];

export interface FormationIssue {
  step: FormationStep;
  /** A field path the UI can focus: "names.0", "parties.<id>.personnummer". */
  field: string;
  code: string;
  severity: "error" | "warning";
  params?: Record<string, string | number>;
}
