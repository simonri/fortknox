// @vitest-environment jsdom
import { afterEach, describe, expect, it } from "vitest";
import {
  INVITE_PROBLEM_FLASH_KEY,
  stashInviteProblem,
  takeInviteProblem,
} from "./invite-problem-flash";

describe("invite problem flash", () => {
  afterEach(() => window.sessionStorage.clear());

  it("hands the stashed problem to the next page load once", () => {
    stashInviteProblem("spent");
    expect(takeInviteProblem()).toBe("spent");
    expect(takeInviteProblem()).toBeNull();
  });

  it("ignores a value that is not a known problem", () => {
    window.sessionStorage.setItem(INVITE_PROBLEM_FLASH_KEY, "toString");
    expect(takeInviteProblem()).toBeNull();
    expect(window.sessionStorage.getItem(INVITE_PROBLEM_FLASH_KEY)).toBeNull();
  });
});
