import { describe, expect, it } from "vitest";
import {
  CONFIRM_LINK_MAX_AGE_SECONDS,
  CONFIRM_LINK_STORAGE_KEY,
  confirmFormAction,
  holdConfirmLinkToken,
  takeConfirmLinkToken,
} from "./confirm-link";

// Port of Accounted's src/lib/auth/__tests__/confirm-link.test.ts, plus the tab hold that replaces its cookie.

describe("confirmFormAction", () => {
  it("posts to the callback with the link query, in order", () => {
    expect(
      confirmFormAction(
        new URLSearchParams("next=%2Freset-password&type=recovery"),
      ),
    ).toBe("/auth/callback?next=%2Freset-password&type=recovery");
  });

  it("keeps the email-change markers the middleware lets through", () => {
    expect(
      confirmFormAction(
        new URLSearchParams("flow=email_change&type=email_change"),
      ),
    ).toBe("/auth/callback?flow=email_change&type=email_change");
  });

  it("never carries a token_hash, even when the page URL was handed one", () => {
    expect(
      confirmFormAction(new URLSearchParams("token_hash=abc&type=signup")),
    ).toBe("/auth/callback?type=signup");
  });

  it("posts to the bare callback when there is no query", () => {
    expect(confirmFormAction(new URLSearchParams())).toBe("/auth/callback");
  });
});

describe("the held token", () => {
  function memoryStorage() {
    const values = new Map<string, string>();
    return {
      values,
      storage: {
        getItem: (key: string) => values.get(key) ?? null,
        setItem: (key: string, value: string) => {
          values.set(key, value);
        },
        removeItem: (key: string) => {
          values.delete(key);
        },
      } as unknown as Storage,
    };
  }

  it("is taken once: the click clears it whatever the outcome", () => {
    const { values, storage } = memoryStorage();
    holdConfirmLinkToken("abc", 1_000, storage);
    expect(takeConfirmLinkToken(1_000, storage)).toBe("abc");
    expect(values.has(CONFIRM_LINK_STORAGE_KEY)).toBe(false);
    expect(takeConfirmLinkToken(1_000, storage)).toBeNull();
  });

  it("is gone after an hour", () => {
    const { values, storage } = memoryStorage();
    holdConfirmLinkToken("abc", 0, storage);
    expect(
      takeConfirmLinkToken(CONFIRM_LINK_MAX_AGE_SECONDS * 1000, storage),
    ).toBeNull();
    expect(values.has(CONFIRM_LINK_STORAGE_KEY)).toBe(false);
  });

  it("degrades to a dead link without storage", () => {
    expect(() => holdConfirmLinkToken("abc", 0, null)).not.toThrow();
    expect(takeConfirmLinkToken(0, null)).toBeNull();
  });
});
