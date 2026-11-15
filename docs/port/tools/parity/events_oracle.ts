/**
 * Oracle for the events module's parity pins (events.api.01): the owner-module values the chunk copied as typed stubs
 * (ruling 1: API_V1_VERSION, QVALIA_PROVIDER, QvaliaApiError, validateApiKey's success shape) and `new URL(u)`'s
 * pathname + search, which the pinned webhook transport sends as the request target.
 * Recorded by record_events.py; nothing here is Accounted code beyond what it imports.
 */

import { createRequire } from "node:module";
import { resolve } from "node:path";
import type * as typescript from "typescript";
import { API_V1_VERSION } from "@/lib/api/v1/version";
import {
  QVALIA_PROVIDER,
  QvaliaApiError,
  type QvaliaErrorKind,
} from "@/lib/invoices/transports/qvalia";

// The compiler API of the Accounted copy (run.mjs runs with it as working directory), as types_oracle.ts.
const ts: typeof typescript = createRequire(
  resolve(process.cwd(), "package.json"),
)("typescript");

export function ownerValues(): unknown {
  return { API_V1_VERSION, QVALIA_PROVIDER };
}

/** What a QvaliaApiError built with these arguments carries (the fields the events port reads). */
export function qvaliaApiError(
  kind: QvaliaErrorKind,
  message: string,
  options?: { httpStatus?: number | null; detail?: string | null },
): unknown {
  const error = new QvaliaApiError(kind, message, options);
  return {
    isError: error instanceof Error,
    name: error.name,
    message: error.message,
    kind: error.kind,
    httpStatus: error.httpStatus,
    detail: error.detail,
  };
}

/** The keys of validateApiKey's success member (the union member with `userId`), each with its optionality,
 * nullability and kinds. */
export function apiKeyValidatedShape(): unknown {
  const root = process.cwd();
  const file = resolve(root, "src/lib/auth/api-keys.ts");
  const program = ts.createProgram([file], {
    strict: true,
    noEmit: true,
    skipLibCheck: true,
    target: ts.ScriptTarget.ES2022,
    moduleResolution: ts.ModuleResolutionKind.Bundler,
    module: ts.ModuleKind.ESNext,
    baseUrl: root,
    paths: { "@/*": ["src/*"] },
  });
  const checker = program.getTypeChecker();
  const source = program.getSourceFile(file);
  if (!source) throw new Error("api-keys.ts not found");
  const moduleSymbol = checker.getSymbolAtLocation(source);
  if (!moduleSymbol) throw new Error("no module symbol");
  const fn = checker
    .getExportsOfModule(moduleSymbol)
    .find((s) => s.name === "validateApiKey");
  if (!fn) throw new Error("validateApiKey not exported");
  const signature = checker.getTypeOfSymbol(fn).getCallSignatures()[0];
  const promised = checker.getAwaitedType(signature.getReturnType());
  if (!promised) throw new Error("no awaited type");
  const members = promised.isUnion() ? promised.types : [promised];
  const ok = members.find((m) => m.getProperty("userId"));
  if (!ok) throw new Error("no success member");
  const props: Record<string, unknown> = {};
  for (const prop of checker.getPropertiesOfType(ok)) {
    const type = checker.getTypeOfSymbol(prop);
    const parts = type.isUnion() ? type.types : [type];
    const kinds = new Set<string>();
    let nullable = false;
    for (const t of parts) {
      if (t.flags & ts.TypeFlags.Null) nullable = true;
      else if (t.flags & ts.TypeFlags.Undefined) continue;
      else if (t.flags & (ts.TypeFlags.String | ts.TypeFlags.StringLiteral))
        kinds.add("string");
      else if (t.flags & ts.TypeFlags.Number) kinds.add("number");
      else if (checker.isArrayType(t)) kinds.add("array");
      else kinds.add(checker.typeToString(t));
    }
    props[prop.name] = {
      optional: !!(prop.flags & ts.SymbolFlags.Optional),
      nullable,
      kinds: [...kinds].sort(),
    };
  }
  return props;
}

/** `[pathname, search]` of `new URL(u)`, or null where it throws. */
export function urlPathSearch(u: string): unknown {
  let parsed: URL;
  try {
    parsed = new URL(u);
  } catch {
    return null;
  }
  return [parsed.pathname, parsed.search];
}
