// Re-record services/api/src/api/tests/parity/auth/scope_catalog.expected.json from the pinned Accounted tree.
//
//   node docs/port/tools/parity/record_auth_scope_catalog.mjs /home/simon/.cache/fortknox/accounted-f55bc8614
//   node_modules/.bin/biome format --write services/api/src/api/tests/parity/auth/scope_catalog.expected.json
//
// src/lib/auth/scope-catalog.ts has no imports, so Node loads it with its own type stripping; every exported value is
// written (a Set as its members, a function as "__fn"). api.api_keys.scope_catalog is generated from the same dump.
import { copyFileSync, mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const accounted = process.argv[2];
if (!accounted)
  throw new Error("usage: record_auth_scope_catalog.mjs <accounted tree>");
const here = path.dirname(fileURLToPath(import.meta.url));
const out = path.resolve(
  here,
  "../../../../services/api/src/api/tests/parity/auth/scope_catalog.expected.json",
);

const copy = path.join(
  mkdtempSync(path.join(tmpdir(), "scope-catalog-")),
  "scope-catalog.ts",
);
copyFileSync(path.join(accounted, "src/lib/auth/scope-catalog.ts"), copy);
const module = await import(pathToFileURL(copy).href);

const values = {};
for (const [name, value] of Object.entries(module)) {
  values[name] =
    value instanceof Set
      ? { __set: [...value] }
      : typeof value === "function"
        ? "__fn"
        : value;
}
writeFileSync(out, `${JSON.stringify(values, null, 2)}\n`);
