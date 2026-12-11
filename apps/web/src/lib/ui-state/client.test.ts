/**
 * Port of Accounted's src/lib/ui-state/__tests__/client.test.ts: persistence POST shape, silent failure, and
 * last-used split-button mode resolution. The TS stubbed global fetch and asserted POST /api/user/ui-state; here the
 * transport is the generated API client (bearer token), so its post is the mock and the path is the API's
 * /user/ui-state.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";

const postMock = vi.fn();

vi.mock("@/lib/client", () => ({
  client: { post: (...args: unknown[]) => postMock(...args) },
}));

import {
  persistUiState,
  rememberCreateMode,
  resolveInitialMode,
  saveUiState,
} from "./client";

const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

beforeEach(() => {
  vi.clearAllMocks();
  postMock.mockResolvedValue({ response: { ok: true, status: 200 } });
});

describe("persistUiState", () => {
  it("POSTs the patch to /user/ui-state", async () => {
    persistUiState({ tx_columns: { hidden: ["account"] } });
    await flush();
    expect(postMock).toHaveBeenCalledWith({
      url: "/user/ui-state",
      headers: { "Content-Type": "application/json" },
      body: { tx_columns: { hidden: ["account"] } },
    });
  });

  it("swallows network failures", async () => {
    postMock.mockRejectedValue(new Error("offline"));
    expect(() =>
      persistUiState({ create_mode: { bookkeeping: "mall" } }),
    ).not.toThrow();
    await flush();
    expect(postMock).toHaveBeenCalledTimes(1);
  });
});

describe("saveUiState", () => {
  it("POSTs the patch to /user/ui-state and hands back the response", async () => {
    const refused = { ok: false, status: 400 };
    postMock.mockResolvedValue({ response: refused });

    await expect(
      saveUiState({ nav_favorites: ["/accounts", "/invoices"] }),
    ).resolves.toBe(refused);
    expect(postMock).toHaveBeenCalledWith({
      url: "/user/ui-state",
      headers: { "Content-Type": "application/json" },
      body: { nav_favorites: ["/accounts", "/invoices"] },
    });
  });

  it("lets a network failure reach the caller", async () => {
    postMock.mockRejectedValue(new Error("offline"));
    await expect(saveUiState({ nav_favorites: [] })).rejects.toThrow("offline");
  });
});

describe("rememberCreateMode", () => {
  it("nests the mode under the surface key", async () => {
    rememberCreateMode("bookkeeping", "mall");
    await flush();
    const { body } = postMock.mock.calls[0][0];
    expect(body).toEqual({ create_mode: { bookkeeping: "mall" } });
  });
});

describe("resolveInitialMode", () => {
  const keys = ["tomt", "mall", "assistent"] as const;

  it("returns the persisted mode when valid", () => {
    const uiState = { create_mode: { bookkeeping: "mall" } };
    expect(resolveInitialMode(uiState, "bookkeeping", keys, "tomt")).toBe(
      "mall",
    );
  });

  it("falls back when the persisted mode is stale", () => {
    const uiState = { create_mode: { bookkeeping: "removed-mode" } };
    expect(resolveInitialMode(uiState, "bookkeeping", keys, "tomt")).toBe(
      "tomt",
    );
  });

  it("falls back when nothing is persisted", () => {
    expect(resolveInitialMode(undefined, "bookkeeping", keys, "tomt")).toBe(
      "tomt",
    );
    expect(resolveInitialMode({}, "other", keys, "assistent")).toBe(
      "assistent",
    );
  });
});
