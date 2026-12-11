/**
 * Port of Accounted's src/lib/settings/__tests__/settings-save-doors.test.ts (tenancy.delta.08).
 *
 * Every settings control saves through useSaveSettings: one PUT, the
 * server's own reason on a refusal. A component writing its own
 * fetch('/api/settings') is the copy coming back, and the copies had drifted
 * (no reason shown, "[object Object]"). The VAT declaration's period chooser
 * keeps its own call on purpose: it shows the refusal inline under the
 * choices instead of in a toast.
 *
 * Fortknox: the door is `apiFetch("/settings", { method: "PUT", ... })` (or a bare fetch of /api/settings with
 * PUT), and the pages live under routes/ instead of app/. Two differences from the TS, both while the port runs:
 * the VAT chooser is expected only once reports has ported VatDeclarationView.tsx, and a file whose Accounted
 * source sits in a delta chunk still open (docs/port/manifest/delta.csv) is still at the previous pin, where it
 * saved on its own: it is left out until its chunk closes, and then counts like any other caller.
 */
import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

const SRC = path.resolve(import.meta.dirname, "../..");
const MANIFEST = path.resolve(SRC, "../../../docs/port/manifest");

const PUT_SETTINGS =
  /(?:apiFetch|fetch)\(\s*["'`](?:\/api)?\/settings["'`]\s*,\s*\{[^}]*?method:\s*["'`]PUT["'`]/s;

function filesUnder(dir: string): string[] {
  if (!fs.existsSync(dir)) return [];
  return fs.readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory())
      return entry.name === "__tests__" ? [] : filesUnder(full);
    return /\.tsx?$/.test(entry.name) && !/\.test\.tsx?$/.test(entry.name)
      ? [full]
      : [];
  });
}

function csvRows(file: string): Record<string, string>[] {
  const records: string[][] = [];
  let field = "";
  let row: string[] = [];
  let quoted = false;
  const text = fs.readFileSync(file, "utf8");
  for (let i = 0; i < text.length; i++) {
    const c = text[i];
    if (quoted) {
      if (c === '"' && text[i + 1] === '"') {
        field += '"';
        i++;
      } else if (c === '"') quoted = false;
      else field += c;
    } else if (c === '"') quoted = true;
    else if (c === ",") {
      row.push(field);
      field = "";
    } else if (c === "\n") {
      row.push(field);
      records.push(row);
      row = [];
      field = "";
    } else if (c !== "\r") field += c;
  }
  if (field || row.length) records.push([...row, field]);
  const [header, ...body] = records;
  return body.map((r) =>
    Object.fromEntries(header.map((name, i) => [name, r[i] ?? ""])),
  );
}

/** Accounted files the re-pin lists in a delta chunk still open: their Fortknox ports are at the previous pin. */
function pendingRepin(): Set<string> {
  const delta = path.join(MANIFEST, "delta.csv");
  if (!fs.existsSync(delta)) return new Set();
  const closed = new Set(["done", "replaced", "dropped"]);
  const open = new Set(
    csvRows(path.join(MANIFEST, "chunks.csv"))
      .filter((r) => !closed.has(r.status))
      .map((r) => r.chunk),
  );
  return new Set(
    csvRows(delta)
      .filter((r) => r.table === "files" && open.has(r.chunk))
      .map((r) => r.key),
  );
}

describe("settings saves", () => {
  it("only the shared hook and the inline VAT chooser call /api/settings themselves", () => {
    const pending = pendingRepin();
    const callers = ["components", "routes"]
      .flatMap((dir) => filesUnder(path.join(SRC, dir)))
      .filter((file) => PUT_SETTINGS.test(fs.readFileSync(file, "utf8")))
      .map((file) => path.relative(SRC, file))
      .filter((file) => !pending.has(`src/${file}`))
      .sort();
    expect(callers).toEqual(
      [
        "components/reports/lazy-views/VatDeclarationView.tsx",
        "components/settings/use-save-settings.ts",
      ].filter((file) => fs.existsSync(path.join(SRC, file))),
    );
  });
});
