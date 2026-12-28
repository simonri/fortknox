// The walk's cases of Accounted's src/lib/onboarding/__tests__/question-first.test.ts; walkQuestions' five come with
// onboarding.api.03.
import { describe, expect, it } from "vitest";
import {
  currentQuestionId,
  isWalkFinished,
  startWalk,
  walkPosition,
  walkReduce,
} from "./question-first";

describe("walkReduce", () => {
  it("starts on the first question", () => {
    const state = startWalk(["a", "b"]);
    expect(currentQuestionId(state)).toBe("a");
    expect(walkPosition(state)).toEqual({ position: 1, total: 2 });
    expect(isWalkFinished(state)).toBe(false);
  });

  it("an answer saves the sentence and moves on", () => {
    const state = walkReduce(startWalk(["a", "b"]), {
      type: "answered",
      id: "a",
      fact: "Saved a.",
    });
    expect(currentQuestionId(state)).toBe("b");
    expect(state.answered).toEqual({ a: "Saved a." });
    expect(state.last).toEqual({ id: "a", fact: "Saved a." });
    expect(walkPosition(state)).toEqual({ position: 2, total: 2 });
  });

  it('"Inte nu" moves on and writes nothing', () => {
    const state = walkReduce(startWalk(["a", "b"]), {
      type: "passed",
      id: "a",
    });
    expect(currentQuestionId(state)).toBe("b");
    expect(state.passed).toEqual(["a"]);
    expect(state.answered).toEqual({});
    expect(state.last).toBeNull();
  });

  it("a pass keeps the line of the earlier answer", () => {
    let state = walkReduce(startWalk(["a", "b", "c"]), {
      type: "answered",
      id: "a",
      fact: "Saved a.",
    });
    state = walkReduce(state, { type: "passed", id: "b" });
    expect(state.last).toEqual({ id: "a", fact: "Saved a." });
  });

  it("an undo returns to the answered question and clears its answer", () => {
    let state = walkReduce(startWalk(["a", "b"]), {
      type: "answered",
      id: "a",
      fact: "Saved a.",
    });
    state = walkReduce(state, { type: "undone", id: "a" });
    expect(currentQuestionId(state)).toBe("a");
    expect(state.answered).toEqual({});
    expect(state.last).toBeNull();
  });

  it("an undo of a question that was not answered changes nothing", () => {
    const state = startWalk(["a", "b"]);
    expect(walkReduce(state, { type: "undone", id: "a" })).toBe(state);
    expect(walkReduce(state, { type: "undone", id: "zzz" })).toBe(state);
  });

  it("ignores an answer for a question that is not on screen", () => {
    const state = startWalk(["a", "b"]);
    expect(walkReduce(state, { type: "answered", id: "b", fact: "x" })).toBe(
      state,
    );
    expect(walkReduce(state, { type: "passed", id: "b" })).toBe(state);
  });

  it("is finished when every shown question is answered or passed", () => {
    let state = startWalk(["a", "b"]);
    state = walkReduce(state, { type: "answered", id: "a", fact: "Saved a." });
    expect(isWalkFinished(state)).toBe(false);
    state = walkReduce(state, { type: "passed", id: "b" });
    expect(isWalkFinished(state)).toBe(true);
    expect(currentQuestionId(state)).toBeNull();
    expect(walkPosition(state)).toEqual({ position: 2, total: 2 });
  });

  it("an undo after the last answer reopens the walk", () => {
    let state = walkReduce(startWalk(["a"]), {
      type: "answered",
      id: "a",
      fact: "Saved a.",
    });
    expect(isWalkFinished(state)).toBe(true);
    state = walkReduce(state, { type: "undone", id: "a" });
    expect(isWalkFinished(state)).toBe(false);
    expect(currentQuestionId(state)).toBe("a");
  });

  it("an empty walk is finished", () => {
    expect(isWalkFinished(startWalk([]))).toBe(true);
  });
});
