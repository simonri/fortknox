/**
 * The walk of Accounted's src/lib/onboarding/question-first.ts (onboarding.api.03's row), copied ahead for
 * HemQuestionFirst. walkQuestions, which picks the questions on the server, comes with that row.
 */

/** What the walk shows of a question (a pick of AppQuestion, lib/questions/app-answer.ts). */
export interface WalkQuestion {
  question_id: string;
  question: string;
  why: string | null;
  options: { id: string; label: string }[];
}

export interface WalkState {
  /** The question ids the walk started with, in order. */
  order: string[];
  /** The place in `order` the walk is at; `order.length` when it is finished. */
  index: number;
  /** What the person answered, by question id: the option's label or their own words. */
  answered: Record<string, string>;
  /** The ids passed with "Inte nu". */
  passed: string[];
  /** The latest answer, while it can be undone. `fact` is the answer as the person gave it. */
  last: { id: string; fact: string } | null;
}

export type WalkAction =
  | { type: "answered"; id: string; fact: string }
  | { type: "passed"; id: string }
  | { type: "undone"; id: string };

export function startWalk(order: readonly string[]): WalkState {
  return { order: [...order], index: 0, answered: {}, passed: [], last: null };
}

/** The id of the question on screen; null when the walk is finished. */
export function currentQuestionId(state: WalkState): string | null {
  return state.order[state.index] ?? null;
}

export function isWalkFinished(state: WalkState): boolean {
  return state.index >= state.order.length;
}

/** The current place as "n of total", n counted from one and never past the total. */
export function walkPosition(state: WalkState): {
  position: number;
  total: number;
} {
  return {
    position: Math.min(state.index + 1, state.order.length),
    total: state.order.length,
  };
}

/** Moves the walk on for an answer or a pass, and back for an undo. Anything not on the walk's current step is ignored. */
export function walkReduce(state: WalkState, action: WalkAction): WalkState {
  if (action.type === "undone") {
    const at = state.order.indexOf(action.id);
    if (at < 0 || !(action.id in state.answered)) return state;
    const answered = { ...state.answered };
    delete answered[action.id];
    return { ...state, index: at, answered, last: null };
  }
  if (currentQuestionId(state) !== action.id) return state;
  if (action.type === "answered") {
    return {
      ...state,
      index: state.index + 1,
      answered: { ...state.answered, [action.id]: action.fact },
      passed: state.passed.filter((id) => id !== action.id),
      last: { id: action.id, fact: action.fact },
    };
  }
  return {
    ...state,
    index: state.index + 1,
    passed: state.passed.includes(action.id)
      ? state.passed
      : [...state.passed, action.id],
    last: state.last,
  };
}
