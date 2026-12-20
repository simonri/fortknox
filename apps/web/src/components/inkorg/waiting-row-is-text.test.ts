/**
 * Port of Accounted's src/components/inkorg/__tests__/waiting-row-is-text.test.ts (documents.web.01).
 * Fortknox: its subject, InkorgList.tsx, is documents.web.02's and not ported yet; until it is this suite is skipped
 * (needs_stub), and switches itself on when the file exists as the port. The patterns allow the double quotes and
 * line breaks biome writes, keeping each assertion.
 *
 * A row of Behöver dig that only waits for the person is the list's normal
 * state, so it reads as muted text. A chip is kept for the rows that deviate
 * (looks paid, overdue, could not be read): the same chip on every row says
 * nothing. Components are not rendered in this suite (vitest runs in `node`),
 * so the wiring is pinned on the component source.
 */
import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

const LIST_PATH = path.resolve(__dirname, "InkorgList.tsx");
const source = fs.existsSync(LIST_PATH)
  ? fs.readFileSync(LIST_PATH, "utf8")
  : "";
const ported = source !== "" && !source.includes("markPortStub");

describe.skipIf(!ported)("Inkorg row status", () => {
  it("the waiting state is muted text, not a chip", () => {
    const from = source.indexOf('status.kind === "waiting"');
    const to = source.indexOf('status.kind === "reading"');
    expect(from).toBeGreaterThan(-1);
    expect(to).toBeGreaterThan(from);
    const branch = source.slice(from, to);
    expect(branch).toContain('t("status_waiting")');
    expect(branch).toContain("text-muted-foreground");
    expect(branch).not.toContain("<Badge");
  });

  it("a row that deviates keeps its chip", () => {
    expect(source).toMatch(
      /status\.kind === "looks_paid" \? \(\s*<Badge variant="warning">/,
    );
    expect(source).toMatch(
      /status\.kind === "unreadable" \? \(\s*<Badge variant="destructive">/,
    );
  });
});
