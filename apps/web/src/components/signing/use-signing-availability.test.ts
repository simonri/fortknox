// @vitest-environment jsdom
import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

/** corporate.web.04 (no Accounted test covers the hook): one shared read per page load, off until answered, asked again after a failure. */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));

const OFF = {
  offered: false,
  available: false,
  arsredovisning: false,
  known: false,
};
const ask = async () => {
  const { useSigningAvailability } = await import("./use-signing-availability");
  const { result } = renderHook(() => useSigningAvailability());
  const first = result.current;
  await act(async () => {});
  return { first, answer: result.current };
};

beforeEach(() => vi.resetModules());
afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

describe("useSigningAvailability", () => {
  it("is off until the one read shared by everyone answered", async () => {
    apiFetch.mockImplementation(async () =>
      Response.json({ data: { offered: true, available: "yes" } }),
    );
    const { first, answer } = await ask();
    expect(first).toEqual(OFF);
    expect(answer).toEqual({ ...OFF, offered: true, known: true });
    expect((await ask()).answer).toEqual(answer);
    expect(apiFetch.mock.calls).toEqual([
      ["/signing/availability", expect.anything()],
    ]);
  });

  it("stays off when the read fails, and the next one asks again", async () => {
    apiFetch.mockRejectedValueOnce(new Error("offline"));
    expect((await ask()).answer).toEqual(OFF);
    apiFetch.mockResolvedValueOnce(Response.json({ data: { offered: true } }));
    expect((await ask()).answer.offered).toBe(true);
  });
});
