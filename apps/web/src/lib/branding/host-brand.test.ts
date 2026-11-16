// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  type HostBrand,
  loadHostBrand,
  NO_HOST_BRAND,
  resetHostBrand,
} from "./host-brand";

// The root layout's resolveRequestBrand (Accounted's src/app/layout.tsx) as the SPA reads it: the brand of the host
// the page is served on, once per page load, and no brand when the read fails (resolveBrandByHost answered null).

const SIFFRA: HostBrand = {
  brand: {
    appName: "Siffra",
    logoUrl: null,
    supportEmail: "support@siffra.se",
    authEmailFrom: null,
    brandColor: "#2563eb",
    fontKey: "lora",
    domain: "app.siffra.se",
  },
  faviconUrl: "https://cdn.siffra.se/icon.png",
  fontPair: {
    display: "var(--font-lora), Georgia, serif",
    body: "var(--font-source-sans), system-ui, sans-serif",
  },
};

afterEach(() => resetHostBrand());

describe("loadHostBrand", () => {
  it("reads the brand of the host the page is served on", async () => {
    const fetchBrand = vi.fn(async () => SIFFRA);
    expect(await loadHostBrand(fetchBrand)).toEqual(SIFFRA);
    expect(fetchBrand).toHaveBeenCalledWith(window.location.host);
  });

  it("reads it once per page load", async () => {
    const fetchBrand = vi.fn(async () => SIFFRA);
    await loadHostBrand(fetchBrand);
    expect(await loadHostBrand(fetchBrand)).toEqual(SIFFRA);
    expect(fetchBrand).toHaveBeenCalledTimes(1);
  });

  it("answers no brand on a default host", async () => {
    expect(await loadHostBrand(async () => NO_HOST_BRAND)).toEqual({
      brand: null,
      faviconUrl: null,
      fontPair: null,
    });
  });

  it("fails open to no brand and asks again next time", async () => {
    const failing = vi.fn(async (): Promise<HostBrand> => {
      throw new Error("network");
    });
    expect(await loadHostBrand(failing)).toEqual(NO_HOST_BRAND);
    const fetchBrand = vi.fn(async () => SIFFRA);
    expect(await loadHostBrand(fetchBrand)).toEqual(SIFFRA);
    expect(fetchBrand).toHaveBeenCalledTimes(1);
  });
});
