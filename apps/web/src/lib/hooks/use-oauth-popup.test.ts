/*
 * Port of Accounted's src/lib/hooks/__tests__/use-oauth-popup.test.ts (web_shell.web.06). The listener scan walks
 * Fortknox's browser sources, the web app's src and the kit's (packages/ui/src); tests sit beside their subjects here,
 * so a test file is left out as Accounted left out __tests__ directories. Accounted's MCP widgets have no browser
 * counterpart in apps/web. Components of other modules still ported at the previous pin keep their own listener; each
 * is allowed only until the chunk that brings it to the f55bc8614 pin closes (routes/_app/-source-pins.ts
 * ownerAtPin), so the ratchet holds from then on with no edit here.
 */
import { readdirSync, readFileSync, statSync } from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";
import { isTrustedPopupMessage } from "@/lib/hooks/use-oauth-popup";
import { ownerAtPin } from "@/routes/_app/-source-pins";

/** Listeners at the previous pin (src-relative), each with the chunk that moves it onto useOAuthPopup. */
const AT_PREVIOUS_PIN: Record<string, string> = {
  "components/extensions/general/ArcimMigrationWorkspace.tsx":
    "integrations_core.delta.02",
  "components/salary/AGIPanel.tsx": "salary.delta.03",
  "components/settings/SkatteverketConnectPanel.tsx": "tenancy.delta.05",
};

const APP = "https://app.accounted.se";
const ownOrigin = (origin: string) => origin === APP;

describe("isTrustedPopupMessage", () => {
  const popup = {} as Window;
  const otherWindow = {} as Window;

  it("accepts a message from the opened window on an allowed origin", () => {
    expect(
      isTrustedPopupMessage({ origin: APP, source: popup }, popup, ownOrigin),
    ).toBe(true);
  });

  it("refuses a same-origin message from another window", () => {
    expect(
      isTrustedPopupMessage(
        { origin: APP, source: otherWindow },
        popup,
        ownOrigin,
      ),
    ).toBe(false);
  });

  it("refuses the opened window posting from a foreign origin", () => {
    expect(
      isTrustedPopupMessage(
        { origin: "https://evil.example", source: popup },
        popup,
        ownOrigin,
      ),
    ).toBe(false);
  });

  it("refuses everything while no window has been opened", () => {
    expect(
      isTrustedPopupMessage({ origin: APP, source: null }, null, ownOrigin),
    ).toBe(false);
  });
});

/**
 * Every OAuth popup listener goes through useOAuthPopup, so none can check
 * the origin and forget the source (or the other way round). The MCP widgets
 * are inline scripts for the host's iframe, not app windows: out of scope.
 */
describe("postMessage listeners", () => {
  const SRC = path.resolve(__dirname, "../..");
  const KIT = path.resolve(SRC, "..", "..", "..", "packages", "ui", "src");
  const HOOK = path.join(SRC, "lib/hooks/use-oauth-popup.ts");

  function sources(dir: string): string[] {
    return readdirSync(dir).flatMap((name) => {
      const full = path.join(dir, name);
      if (statSync(full).isDirectory()) {
        return name === "__tests__" || name === "node_modules"
          ? []
          : sources(full);
      }
      return /\.tsx?$/.test(name) && !/\.test\.tsx?$/.test(name) ? [full] : [];
    });
  }

  it("live only in useOAuthPopup", () => {
    const offenders = [...sources(SRC), ...sources(KIT)]
      .filter((file) => file !== HOOK)
      .filter((file) =>
        /addEventListener\(\s*['"]message['"]/.test(readFileSync(file, "utf8")),
      )
      .map((file) => path.relative(SRC, file))
      .filter(
        (rel) => !(rel in AT_PREVIOUS_PIN && !ownerAtPin(AT_PREVIOUS_PIN[rel])),
      );
    expect(offenders).toEqual([]);
  });
});
