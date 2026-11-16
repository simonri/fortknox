// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { loadHostBrand, resetHostBrand } from "./host-brand";
import type { PublicBrand } from "./public-brand";

// The root layout's resolveRequestBrand (Accounted's src/app/layout.tsx) as the SPA reads it: the brand of the host
// the page is served on, once per page load, and no brand when the read fails (resolveBrandByHost answered null).

const SIFFRA: PublicBrand = {
  appName: "Siffra",
  logoUrl: null,
  supportEmail: "support@siffra.se",
  authEmailFrom: null,
  brandColor: "#2563eb",
  fontKey: "default",
  domain: "app.siffra.se",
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
    expect(await loadHostBrand(async () => null)).toBeNull();
  });

  it("fails open to no brand and asks again next time", async () => {
    const failing = vi.fn(async (): Promise<PublicBrand | null> => {
      throw new Error("network");
    });
    expect(await loadHostBrand(failing)).toBeNull();
    const fetchBrand = vi.fn(async () => SIFFRA);
    expect(await loadHostBrand(fetchBrand)).toEqual(SIFFRA);
    expect(fetchBrand).toHaveBeenCalledTimes(1);
  });
});
