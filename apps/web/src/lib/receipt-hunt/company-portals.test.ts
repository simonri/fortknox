// The normalizePortalUrl cases of Accounted's src/lib/receipt-hunt/__tests__/company-portals.test.ts, for the browser half
// of the port; every case also runs in services/api/src/api/tests/purchasing/test_receipt_hunt_company_portals.py.

import { describe, expect, it } from "vitest";
import { normalizePortalUrl } from "./company-portals";

describe("normalizePortalUrl", () => {
  const ok = (url: string) => ({ ok: true, url });

  it("adds https to a link pasted without a scheme", () => {
    expect(normalizePortalUrl("minasidor.telia.se/foretag")).toEqual(
      ok("https://minasidor.telia.se/foretag"),
    );
    expect(normalizePortalUrl("  ellevio.se  ")).toEqual(
      ok("https://ellevio.se"),
    );
    expect(normalizePortalUrl("//ellevio.se/mina-sidor")).toEqual(
      ok("https://ellevio.se/mina-sidor"),
    );
    expect(normalizePortalUrl("portal.example.se:8443/fakturor")).toEqual(
      ok("https://portal.example.se:8443/fakturor"),
    );
  });

  it("drops the query string, where sessions and one-time tokens ride", () => {
    expect(
      normalizePortalUrl("minasidor.telia.se/foretag?session=abc"),
    ).toEqual(ok("https://minasidor.telia.se/foretag"));
    expect(
      normalizePortalUrl("https://x.example.se/a?token=1&b=2#top"),
    ).toEqual(ok("https://x.example.se/a#top"));
  });

  it("keeps the path and the fragment a hash-routed portal needs", () => {
    expect(
      normalizePortalUrl(
        "https://admin.microsoft.com/#/billing/bills-payments/invoices",
      ),
    ).toEqual(
      ok("https://admin.microsoft.com/#/billing/bills-payments/invoices"),
    );
    expect(normalizePortalUrl("HTTPS://Minasidor.Telia.SE/Foretag")).toEqual(
      ok("https://minasidor.telia.se/Foretag"),
    );
  });

  it("moves an http link to https", () => {
    expect(normalizePortalUrl("http://minasidor.telia.se/foretag")).toEqual(
      ok("https://minasidor.telia.se/foretag"),
    );
    expect(normalizePortalUrl("HTTP://Ellevio.se?x=1")).toEqual(
      ok("https://ellevio.se"),
    );
    expect(normalizePortalUrl("http://user:pass@minasidor.telia.se")).toEqual({
      ok: false,
    });
  });

  it("refuses every other scheme", () => {
    for (const bad of [
      "javascript:alert(1)",
      "JavaScript:alert(document.cookie)",
      "data:text/html,<script>alert(1)</script>",
      "ftp://files.example.se",
      "mailto:faktura@telia.se",
      "file:///etc/passwd",
    ]) {
      expect(normalizePortalUrl(bad), bad).toEqual({ ok: false });
    }
  });

  it("refuses a user name or password in the link", () => {
    expect(normalizePortalUrl("https://user:pass@minasidor.telia.se")).toEqual({
      ok: false,
    });
    expect(normalizePortalUrl("user@minasidor.telia.se")).toEqual({
      ok: false,
    });
  });

  it("refuses a host without a dot, whitespace, and nothing at all", () => {
    for (const bad of [
      "localhost",
      "https://localhost:3000",
      "https://telia.",
      "minasidor telia.se",
      "",
      "   ",
      null,
      undefined,
    ]) {
      expect(normalizePortalUrl(bad as string), String(bad)).toEqual({
        ok: false,
      });
    }
  });

  it("refuses a link longer than 2048 characters", () => {
    expect(
      normalizePortalUrl(`https://x.example.se/${"a".repeat(2048)}`),
    ).toEqual({ ok: false });
    const longest = `https://x.example.se/${"a".repeat(2048 - "https://x.example.se/".length)}`;
    expect(normalizePortalUrl(longest)).toEqual(ok(longest));
  });
});
