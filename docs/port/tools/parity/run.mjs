#!/usr/bin/env node
// Golden parity recorder (PLAN §6.2): runs one exported Accounted TS function over every case of a fixture and
// writes what it returned, so the Python port can be compared against Accounted's own behavior.
//
//   node docs/port/tools/parity/run.mjs <module> <export> <fixture.json[.gz]> [--out expected.json[.gz]]
//                                       [--conditions <name>]... [--dir <parity copy>]
//
// <module>   a path inside the Accounted copy (src/lib/money.ts), an absolute path, or parity:<file> for a file
//            of this directory (parity:idioms.ts holds inline idioms such as Math.round(x * 100) / 100).
// <export>   the export to call; `default` for the default export, a.b for a member of an exported object.
// fixture    {"cases": [{"args": [...]}, ...]} in the tagged encoding below.
// --out      where to write {"module", "export", "source_rev", "cases": [{"args", "result"}]}; stdout if omitted.
//            A .gz suffix writes gzip (deterministic: no name, mtime 0).
//
// Encoding, both ways (args are revived, results serialized):
//   finite non-zero numbers  plain JSON numbers, shortest round-trip digits (Python: parse_float=Decimal)
//   -0, NaN, ±Infinity       {"$num": "-0" | "NaN" | "Infinity" | "-Infinity"}
//   Date                     {"$date": "<toISOString()>"} ("Invalid Date" for an invalid one)
//   bigint                   {"$bigint": "<digits>"}
//   decimal.js/big.js value  {"$decimal": "<toString()>"}
//   undefined                {"$undefined": true}
//   Map / Set                {"$map": [[k, v], ...]} / {"$set": [...]}
//   a thrown error           result {"$throws": {"name", "message"}}
// Object keys are written sorted, one case per line, so a re-record diffs cleanly.
//
// The script re-executes itself under the copy's tsx with the copy as working directory, so `@/` imports resolve
// through Accounted's own tsconfig. Run docs/port/tools/parity/setup.sh first.
import { spawnSync } from "node:child_process";
import { existsSync, readFileSync, writeFileSync } from "node:fs";
import { dirname, isAbsolute, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { gunzipSync, gzipSync } from "node:zlib";

const HERE = dirname(fileURLToPath(import.meta.url));
const DEFAULT_DIR = resolve(
  process.env.XDG_CACHE_HOME || resolve(process.env.HOME || "", ".cache"),
  "fortknox",
  "accounted-parity",
);

function usage(message) {
  if (message) console.error(`run.mjs: ${message}`);
  console.error(
    "usage: node run.mjs <module> <export> <fixture.json[.gz]> [--out file] [--conditions name]... [--dir copy]",
  );
  process.exit(2);
}

function parseArgs(argv) {
  const positional = [];
  const conditions = [];
  let out = null;
  let dir = process.env.PARITY_DIR || DEFAULT_DIR;
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg === "--out") out = argv[++i];
    else if (arg === "--conditions") conditions.push(argv[++i]);
    else if (arg === "--dir") dir = argv[++i];
    else if (arg.startsWith("--")) usage(`unknown option ${arg}`);
    else positional.push(arg);
    if (argv[i] === undefined) usage(`${arg} needs a value`);
  }
  if (positional.length !== 3) usage();
  const [module, exportName, fixture] = positional;
  return { module, exportName, fixture, out, conditions, dir: resolve(dir) };
}

// ── parent: re-exec under the copy's tsx ─────────────────────────────────────────────────────────────────────────

function reexec(opts) {
  const tsx = resolve(opts.dir, "node_modules", ".bin", "tsx");
  if (!existsSync(tsx)) {
    console.error(
      `run.mjs: no tsx in ${opts.dir}; run docs/port/tools/parity/setup.sh first`,
    );
    process.exit(1);
  }
  // Paths the caller gave are relative to their working directory, which the child does not share.
  const childArgs = [
    ...opts.conditions.flatMap((c) => ["--conditions", c]),
    fileURLToPath(import.meta.url),
    opts.module, // resolved in the child: against the copy, or this directory for parity:
    opts.exportName,
    resolve(opts.fixture),
    ...(opts.out ? ["--out", resolve(opts.out)] : []),
    "--dir",
    opts.dir,
  ];
  const child = spawnSync(tsx, childArgs, {
    cwd: opts.dir,
    stdio: "inherit",
    // TZ pinned so Date-returning functions record the same instants on every machine; tsx's own loader
    // deprecation notice is noise on stderr.
    env: {
      ...process.env,
      PARITY_CHILD: "1",
      TZ: process.env.TZ || "UTC",
      NODE_OPTIONS:
        `${process.env.NODE_OPTIONS || ""} --disable-warning=DEP0205`.trim(),
    },
  });
  if (child.error) throw child.error;
  process.exit(child.status ?? 1);
}

// ── encoding ──────────────────────────────────────────────────────────────────────────────────────────────────────

function encodeNumber(n) {
  if (Object.is(n, -0)) return { $num: "-0" };
  if (!Number.isFinite(n)) return { $num: String(n) };
  return n;
}

function isDecimalLike(v) {
  const name = v?.constructor?.name;
  return (
    (name === "Decimal" || name === "Big" || name === "BigNumber") &&
    typeof v.toFixed === "function"
  );
}

function encode(v, seen = new Set()) {
  if (v === undefined) return { $undefined: true };
  if (v === null || typeof v === "string" || typeof v === "boolean") return v;
  if (typeof v === "number") return encodeNumber(v);
  if (typeof v === "bigint") return { $bigint: v.toString() };
  if (typeof v === "function" || typeof v === "symbol")
    throw new Error(`cannot serialize a ${typeof v}`);
  if (v instanceof Date)
    return {
      $date: Number.isNaN(v.getTime()) ? "Invalid Date" : v.toISOString(),
    };
  if (isDecimalLike(v)) return { $decimal: v.toString() };
  if (seen.has(v)) throw new Error("cannot serialize a cyclic value");
  seen.add(v);
  let out;
  if (Array.isArray(v)) out = v.map((x) => encode(x, seen));
  else if (v instanceof Map)
    out = { $map: [...v].map(([k, x]) => [encode(k, seen), encode(x, seen)]) };
  else if (v instanceof Set) out = { $set: [...v].map((x) => encode(x, seen)) };
  else {
    out = {};
    for (const key of Object.keys(v).sort()) out[key] = encode(v[key], seen);
  }
  seen.delete(v);
  return out;
}

function revive(v) {
  if (Array.isArray(v)) return v.map(revive);
  if (v === null || typeof v !== "object") return v;
  const keys = Object.keys(v);
  if (keys.length === 1) {
    const [tag] = keys;
    const x = v[tag];
    if (tag === "$num") return Number(x);
    if (tag === "$date") return new Date(x);
    if (tag === "$bigint") return BigInt(x);
    if (tag === "$undefined") return undefined;
    if (tag === "$map")
      return new Map(x.map(([k, y]) => [revive(k), revive(y)]));
    if (tag === "$set") return new Set(x.map(revive));
    if (tag === "$decimal")
      throw new Error(
        "$decimal args are not supported: pass the value the TS takes",
      );
  }
  const out = {};
  for (const key of keys) out[key] = revive(v[key]);
  return out;
}

// ── child: load, run, write ───────────────────────────────────────────────────────────────────────────────────────

function readJson(path) {
  const raw = readFileSync(path);
  return JSON.parse(
    (path.endsWith(".gz") ? gunzipSync(raw) : raw).toString("utf8"),
  );
}

function sourceRev(dir) {
  try {
    return readFileSync(resolve(dir, ".parity-source-rev"), "utf8").trim();
  } catch {
    return null;
  }
}

function resolveModule(spec, dir) {
  if (spec.startsWith("parity:"))
    return resolve(HERE, spec.slice("parity:".length));
  return isAbsolute(spec) ? spec : resolve(dir, spec);
}

async function record(opts) {
  const path = resolveModule(opts.module, opts.dir);
  if (!existsSync(path)) usage(`no module at ${path}`);
  const mod = await import(pathToFileURL(path).href);
  let fn = mod;
  for (const part of opts.exportName.split(".")) fn = fn?.[part];
  if (typeof fn !== "function")
    usage(`${opts.module} has no function export ${opts.exportName}`);

  const fixture = readJson(opts.fixture);
  if (!Array.isArray(fixture?.cases))
    usage(`${opts.fixture} has no "cases" array`);

  const lines = [];
  for (const [i, c] of fixture.cases.entries()) {
    if (!Array.isArray(c?.args)) usage(`case ${i} has no "args" array`);
    let result;
    try {
      result = encode(await fn(...revive(c.args)));
    } catch (err) {
      result = {
        $throws: {
          message: String(err?.message ?? err),
          name: String(err?.name ?? "Error"),
        },
      };
    }
    // Args are written back as given (already tagged), so the Python side reads exactly what the fixture said.
    lines.push(JSON.stringify({ args: c.args, result }));
  }

  const header = JSON.stringify({
    export: opts.exportName,
    module: opts.module,
    source_rev: sourceRev(opts.dir),
  });
  const body = `${header.slice(0, -1)},"cases":[\n${lines.join(",\n")}\n]}\n`;
  if (!opts.out) process.stdout.write(body);
  else if (opts.out.endsWith(".gz"))
    writeFileSync(opts.out, gzipSync(body, { level: 9 }));
  else writeFileSync(opts.out, body);
  if (opts.out) console.error(`run.mjs: ${lines.length} cases -> ${opts.out}`);
}

const opts = parseArgs(process.argv.slice(2));
if (process.env.PARITY_CHILD) await record(opts);
else reexec(opts);
