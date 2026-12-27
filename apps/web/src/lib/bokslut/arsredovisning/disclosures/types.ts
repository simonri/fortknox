// How the K3 disclosure matrix reaches the web, from Accounted's src/lib/bokslut/arsredovisning/disclosures/types.ts. The
// matrix itself is evaluated by the API (api/annual_report/disclosures).

/** Where the requirement is met in the document. */
export type DisclosurePlacement = "management_report" | "principles" | "note";

export type DisclosureProducer = "generated" | "typed" | "confirmed";

/**
 * - applies: the requirement applies (from the books, the form or the profile);
 * - ask: the user must say whether it applies (answer.applies);
 * - not_applicable: nothing to disclose.
 */
export type DisclosureApplicability = "applies" | "ask" | "not_applicable";

/** The user's answer for one requirement (arsredovisning_narratives.disclosure_answers). */
export interface DisclosureAnswer {
  /** The answer to the requirement's question, for 'ask' requirements. */
  applies?: boolean | null;
  /** Typed text. */
  text?: string | null;
  /** One of the requirement's choices. */
  choice?: string | null;
  /** The user confirmed the statement. */
  confirmed?: boolean;
}

export type DisclosureAnswers = Readonly<Record<string, DisclosureAnswer>>;

export interface DisclosureChoice {
  value: string;
  label: string;
  /**
   * What the document prints for this choice. Null asks for typed text as
   * well; an empty string prints nothing (an answer, not a disclosure).
   */
  text: string | null;
}

export type DisclosureStatus =
  | "met"
  | "missing"
  | "not_applicable"
  | "unsupported";

export interface DisclosureEvaluation {
  id: string;
  code: string;
  title: string;
  /** The K3 taxonomy concept of the printed text (null: none). */
  concept: string | null;
  sources: readonly string[];
  placement: DisclosurePlacement;
  producer: DisclosureProducer;
  applicability: DisclosureApplicability;
  status: DisclosureStatus;
  /** What the document prints for this requirement (null: nothing of its own). */
  content: string | null;
  /** The message when missing or unsupported. */
  message: string | null;
  /** For the editor: what the user is asked. */
  question: string | null;
  text_label: string | null;
  confirmation: string | null;
  choices: readonly DisclosureChoice[];
  hint: string | null;
  /** Met by an existing field or check (the matrix lists it, the editor does not ask). */
  existing: string | null;
}

/**
 * Whether this is the first year the company applies K3 (K3 35.3), from the
 * per-year framework record and the profile (model.ts):
 *   - not_first: the previous year was prepared under K3;
 *   - new_company: the company"s first financial report (no earlier year
 *     under any framework);
 *   - after_k2: the previous year was prepared under K2 (not supported yet:
 *     AR-K3-FIRST-YEAR-UNSUPPORTED);
 *   - unknown: neither the records nor the profile say.
 */
export type K3FirstYearStatus =
  | "not_first"
  | "new_company"
  | "after_k2"
  | "unknown";
