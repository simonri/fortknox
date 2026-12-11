/**
 * The browser-visible type of Accounted's src/lib/questions/fact-questions.ts (agent.api.25's row, the server read of
 * the question behind each fact): what GET /agent/memory answers as a row's answered_question. Copied by
 * tenancy.delta.03 for the memory panel (components/settings/agent-memory-row.ts); the read stays with that row.
 */
export interface AnsweredQuestionOfFact {
  question: string;
  /** The label of the option the person chose, or the text they wrote. */
  answer: string;
}
