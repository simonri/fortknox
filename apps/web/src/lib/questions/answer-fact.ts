/**
 * A person's answer in words: the answer as they gave it, and the fact it
 * saves, the question and the answer in one sentence ("<question> Svar:
 * <answer>"). Pure and client-safe: the doors that save the sentence and the
 * views that read it back share this one wording.
 *
 * Web copy of Accounted's src/lib/questions/answer-fact.ts (agent.api.25's row), copied by tenancy.delta.03 for the
 * memory panel (components/settings/agent-memory-row.ts). answerAsGiven, which reads a CompanyQuestion
 * (lib/questions/types.ts, not ported yet), comes with that row.
 */

/** The languages an answer is saved in. */
export const ANSWER_LOCALES = ["sv", "en"] as const;
export type AnswerLocale = (typeof ANSWER_LOCALES)[number];

/** The fact an answer becomes: the question and the answer in one sentence. */
export function answerFactContent(
  question: string,
  answer: string,
  locale: AnswerLocale,
): string {
  return `${question.trim()} ${locale === "en" ? "Answer" : "Svar"}: ${answer.trim()}`;
}

/**
 * Whether a stored fact text is the sentence that answer saved, in either
 * language. False for a text that was changed since, and for a fact worded
 * any other way.
 */
export function isAnswerFactContent(
  content: string,
  question: string,
  answer: string,
): boolean {
  const stored = content.trim();
  return ANSWER_LOCALES.some(
    (locale) => stored === answerFactContent(question, answer, locale),
  );
}
