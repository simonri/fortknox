/**
 * Port of Accounted's src/lib/ui-state/__tests__/fab-preference.test.ts: each floating button stores its own hide
 * choice, and hiding one must never write the other's. The TS stubbed global fetch and asserted /api/user/...; here
 * the transport is apiFetch (the API client with the bearer token), so it is the mock and the paths are the API's.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";

const apiFetchMock = vi.fn(
  async (_path: string, _init: { method?: string; body?: unknown }) =>
    new Response("{}"),
);

vi.mock("@/lib/extensions/api-fetch", () => ({
  apiFetch: (path: string, init: { method?: string; body?: unknown }) =>
    apiFetchMock(path, init),
}));

import { saveFabHidden, storedFabHidden } from "./fab-preference";

beforeEach(() => {
  apiFetchMock.mockClear();
});

describe("saveFabHidden", () => {
  it("writes the assistant button to the preferences endpoint", async () => {
    await saveFabHidden("assistant", true);
    const [url, init] = apiFetchMock.mock.calls[0];
    expect(url).toBe("/user/preferences");
    expect(init.method).toBe("PATCH");
    expect(JSON.parse(String(init.body))).toEqual({ hide_assistant_fab: true });
  });

  it("writes the support button to the ui state, and nothing about the assistant one", async () => {
    await saveFabHidden("support", false);
    const [url, init] = apiFetchMock.mock.calls[0];
    expect(url).toBe("/user/ui-state");
    expect(init.method).toBe("POST");
    expect(JSON.parse(String(init.body))).toEqual({
      support_fab_hidden: false,
    });
  });
});

describe("storedFabHidden", () => {
  const data = { hide_assistant_fab: true, support_fab_hidden: false };

  it("reads each button from its own field", () => {
    expect(storedFabHidden("assistant", data)).toBe(true);
    expect(storedFabHidden("support", data)).toBe(false);
    expect(
      storedFabHidden("support", {
        hide_assistant_fab: false,
        support_fab_hidden: true,
      }),
    ).toBe(true);
  });

  it("is shown (not hidden) when nothing is stored", () => {
    expect(storedFabHidden("support", null)).toBe(false);
    expect(storedFabHidden("assistant", {})).toBe(false);
  });
});
