import { readdirSync, readFileSync } from "node:fs";
import { join, relative, resolve } from "node:path";
import { describe, expect, it } from "vitest";

/**
 * Every file the browser saves goes through lib/browser/download-file: the
 * hand-rolled copies revoked the object URL in the same tick as the click
 * (which can abort the save in Firefox and Safari), some clicked a detached
 * anchor, none had a deadline, and each read a refusal its own way. An anchor
 * `download` assignment anywhere else is a new copy of that boilerplate.
 *
 * Fortknox: Accounted's src/lib/browser/__tests__/hand-rolled-downloads.test.ts (web_shell.delta.03). It scans the
 * web app and the kit (packages/ui), the two trees Accounted's src became. Its file routes are API URLs here
 * (apiUrl(...), no `/api/` prefix), so the new-tab guard also matches apiUrl(.
 */

const REPO = resolve(__dirname, "../../../../..");
const ROOTS = ["apps/web/src", "packages/ui/src"];
const ALLOWED = new Set(["apps/web/src/lib/browser/download-file.ts"]);

/**
 * Ports still at b0b481b9d that saved a file by hand; at f55bc8614 each goes through downloadFile. Each entry
 * leaves this set when the delta chunk named beside it brings the file to the pin; the last case fails while an
 * entry here no longer offends, so the set only shrinks.
 */
const BEHIND_PIN = new Map<string, string>([
  ["apps/web/src/components/salary/AGIPanel.tsx", "salary.delta.03"],
  ["apps/web/src/routes/_app/invoices/$id/index.tsx", "invoicing.delta.01"],
  ["apps/web/src/routes/_app/salary/runs/$id/index.tsx", "salary.delta.01"],
]);

function sourceFiles(dir: string): string[] {
  const out: string[] = [];
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    if (
      entry.name === "__tests__" ||
      entry.name === "node_modules" ||
      entry.name.startsWith(".")
    )
      continue;
    const full = join(dir, entry.name);
    if (entry.isDirectory()) out.push(...sourceFiles(full));
    else if (
      /\.(ts|tsx)$/.test(entry.name) &&
      !/\.test\.tsx?$/.test(entry.name)
    )
      out.push(full);
  }
  return out;
}

const files = ROOTS.flatMap((root) => sourceFiles(join(REPO, root))).map(
  (file) => relative(REPO, file),
);

function savesByHand(file: string): boolean {
  return /\.download\s*=(?!=)/.test(readFileSync(join(REPO, file), "utf8"));
}

describe("browser downloads", () => {
  it("save files only through lib/browser/download-file", () => {
    const offenders = files
      .filter((file) => !ALLOWED.has(file) && !BEHIND_PIN.has(file))
      .filter(savesByHand);

    expect(offenders).toEqual([]);
  });

  /**
   * A file route opened in a new tab: the route answers
   * Content-Disposition: attachment, so the tab starts a download and closes
   * itself, and a browser that asks where to save each file (Opera with that
   * setting on) loses the download with the tab. Exports go through
   * useExportDownload, which saves from the page. Opening a document to view
   * it (an /inline route) is not a download.
   */
  it("never open a file route in a new tab", () => {
    const offenders = files.flatMap((file) =>
      [
        ...readFileSync(join(REPO, file), "utf8").matchAll(
          /window\.open\(\s*([^,)]*)/g,
        ),
      ]
        .map((match) => match[1] ?? "")
        .filter(
          (target) =>
            /\/api\/|apiUrl\(|[eE]xport|\.href\b/.test(target) &&
            !target.includes("/inline"),
        )
        .map((target) => `${file}: ${target.trim()}`),
    );

    expect(offenders).toEqual([]);
  });

  it("lists behind the pin only files that still save by hand", () => {
    const fixed = [...BEHIND_PIN.keys()].filter(
      (file) => !files.includes(file) || !savesByHand(file),
    );
    expect(fixed).toEqual([]);
  });
});
