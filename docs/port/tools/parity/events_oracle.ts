/**
 * Oracle for the events module's parity pins (events.api.01): the owner-module values the chunk copied as typed stubs
 * (ruling 1: API_V1_VERSION, QVALIA_PROVIDER, QvaliaApiError, validateApiKey's success and refusal shapes,
 * ApiKeyMode's literals) and `new URL(u)`'s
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

/** api-keys.ts through the compiler: its type checker and its exports. */
function apiKeysModule(): {
  checker: typescript.TypeChecker;
  exports: typescript.Symbol[];
} {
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
  return { checker, exports: checker.getExportsOfModule(moduleSymbol) };
}

/** The members of validateApiKey's awaited return type (the success object and the refusal). */
function validateApiKeyMembers(): {
  checker: typescript.TypeChecker;
  members: typescript.Type[];
} {
  const { checker, exports } = apiKeysModule();
  const fn = exports.find((s) => s.name === "validateApiKey");
  if (!fn) throw new Error("validateApiKey not exported");
  const signature = checker.getTypeOfSymbol(fn).getCallSignatures()[0];
  const promised = checker.getAwaitedType(signature.getReturnType());
  if (!promised) throw new Error("no awaited type");
  return { checker, members: promised.isUnion() ? promised.types : [promised] };
}

/** Each property of an object type with its optionality, nullability and kinds. */
function shapeOf(
  checker: typescript.TypeChecker,
  object: typescript.Type,
): Record<string, unknown> {
  const props: Record<string, unknown> = {};
  for (const prop of checker.getPropertiesOfType(object)) {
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

/** The keys of validateApiKey's success member (the union member with `userId`), each with its optionality,
 * nullability and kinds. */
export function apiKeyValidatedShape(): unknown {
  const { checker, members } = validateApiKeyMembers();
  const ok = members.find((m) => m.getProperty("userId"));
  if (!ok) throw new Error("no success member");
  return shapeOf(checker, ok);
}

/** The keys of validateApiKey's refusal member (`{ error: string; status: number }`), as apiKeyValidatedShape. */
export function apiKeyRefusedShape(): unknown {
  const { checker, members } = validateApiKeyMembers();
  const refused = members.filter((m) => !m.getProperty("userId"));
  if (refused.length !== 1) throw new Error("expected one refusal member");
  return shapeOf(checker, refused[0]);
}

/** The sorted string literals of `export type ApiKeyMode`, and of the success member's `mode` (the same union). */
export function apiKeyModeValues(): unknown {
  const { checker, exports } = apiKeysModule();
  const alias = exports.find((s) => s.name === "ApiKeyMode");
  if (!alias) throw new Error("ApiKeyMode not exported");
  const literals = (type: typescript.Type): string[] =>
    (type.isUnion() ? type.types : [type])
      .map((t) => {
        if (!t.isStringLiteral())
          throw new Error("ApiKeyMode member is not a string literal");
        return t.value;
      })
      .sort();
  const { members } = validateApiKeyMembers();
  const mode = members
    .find((m) => m.getProperty("userId"))
    ?.getProperty("mode");
  if (!mode) throw new Error("no mode on the success member");
  return {
    ApiKeyMode: literals(checker.getDeclaredTypeOfSymbol(alias)),
    mode: literals(checker.getTypeOfSymbol(mode)),
  };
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

/**
 * WEBHOOK_VERIFICATION_RESPONSE_FIELDS, the zod field set the v1 webhook routes spread into `z.object`: its key order,
 * the enum's options, and for every key and every probe whether that field's schema accepts it (an `undefined` probe
 * is the key left out, which z.object hands the field schema as undefined) and, when it does, the parsed value.
 */
export async function webhookVerificationResponseFields(
  probes: unknown[],
): Promise<unknown> {
  // Dynamic, so the other pins do not load verification.ts; its own zod instance, never a second copy.
  const { WEBHOOK_VERIFICATION_RESPONSE_FIELDS: fields } = await import(
    "@/lib/webhooks/verification"
  );
  const parses: Record<string, unknown[]> = {};
  for (const [key, schema] of Object.entries(fields)) {
    parses[key] = probes.map((probe) => {
      const parsed = schema.safeParse(probe);
      return parsed.success ? { ok: true, value: parsed.data } : { ok: false };
    });
  }
  return {
    keys: Object.keys(fields),
    statuses: fields.verification_status.options,
    parses,
  };
}
