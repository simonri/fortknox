import { describe, expect, it } from "vitest";
import { backupRedirectHref } from "./backup-redirect";

// Accounted had no test for the backup redirect page; these pin what its page did with searchParams.
describe("backupRedirectHref", () => {
  it("lands on the export view's cloud-backup card", () => {
    expect(backupRedirectHref("")).toBe("/import?view=export#cloud-backup");
  });

  it("carries the OAuth callback's params along", () => {
    expect(backupRedirectHref("?cloud_backup=connected_first")).toBe(
      "/import?cloud_backup=connected_first&view=export#cloud-backup",
    );
  });

  it("never lets an incoming view override the export view", () => {
    expect(backupRedirectHref("?view=import&x=1")).toBe(
      // URLSearchParams.set replaces the incoming value where it stood, as in the TS.
      "/import?view=export&x=1#cloud-backup",
    );
  });

  it("drops a repeated param, which Next handed over as an array", () => {
    expect(backupRedirectHref("?a=1&a=2&b=3")).toBe(
      "/import?b=3&view=export#cloud-backup",
    );
  });
});
