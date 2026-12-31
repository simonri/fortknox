/** The legal pages as text, for the suites that hold their wording to the code (Accounted's app/(public)/privacy/__tests__). */
import fs from "node:fs";
import path from "node:path";

export const WEB_SRC = path.resolve(__dirname, "..");
export const REPO_ROOT = path.resolve(WEB_SRC, "../../..");

export const DPA_FILE = path.join(WEB_SRC, "routes/dpa.tsx");
export const PRIVACY_FILE = path.join(WEB_SRC, "routes/privacy.tsx");

/** A file under apps/web/src. */
export function read(rel: string): string {
  return fs.readFileSync(path.join(WEB_SRC, rel), "utf8");
}

/** A file under the repo root. */
export function readRepo(rel: string): string {
  return fs.readFileSync(path.join(REPO_ROOT, rel), "utf8");
}

/** Source with comment lines dropped, so prose about a pattern is never mistaken for the pattern. */
export function code(src: string): string {
  return src
    .split("\n")
    .filter((line) => !/^\s*(\*|\/\/|\/\*)/.test(line))
    .join("\n");
}

/** Whitespace folded: JSX wraps prose over many lines. */
export function flat(src: string): string {
  return src.replace(/\s+/g, " ");
}
