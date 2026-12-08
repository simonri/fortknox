/**
 * Oracle for the src/types/index.ts port (platform.api.07) and the src/types/skatteverket.ts port (platform.api.08): its runtime values, and the TS compiler's view of every
 * exported type (each union's members, each object type's keys with their optionality, nullability and kinds).
 * Recorded by record_platform_types.py; nothing here is Accounted code beyond the values it imports.
 */

import { createRequire } from "node:module";
import { resolve } from "node:path";
import type * as typescript from "typescript";
import {
  CARD_ISSUERS,
  COMPANY_MIGRATION_RESET_COUNT_KEYS,
  CURRENCIES,
  FOREIGN_CURRENCIES,
  INVOICE_QR_MODES,
  SUPPLIER_INVOICE_REVERSE_CHARGE_KINDS,
  TRANSACTION_FALLBACK_DESCRIPTION,
  TRANSACTION_METHODS,
  VAT_RUTA_LABELS,
} from "@/types";

// The compiler API of the Accounted copy (run.mjs runs with it as working directory): this file sits in Fortknox,
// whose own `typescript` is the native 7.x CLI without a JS API.
const ts: typeof typescript = createRequire(
  resolve(process.cwd(), "package.json"),
)("typescript");

/** The file's runtime exports (nine at the f55bc8614 pin). run.mjs sorts object keys, so VAT_RUTA_LABELS goes as entries to keep its order. */
export function runtimeValues(): unknown {
  return {
    CARD_ISSUERS: [...CARD_ISSUERS],
    COMPANY_MIGRATION_RESET_COUNT_KEYS: [...COMPANY_MIGRATION_RESET_COUNT_KEYS],
    CURRENCIES: [...CURRENCIES],
    FOREIGN_CURRENCIES: [...FOREIGN_CURRENCIES],
    INVOICE_QR_MODES: [...INVOICE_QR_MODES],
    SUPPLIER_INVOICE_REVERSE_CHARGE_KINDS: [
      ...SUPPLIER_INVOICE_REVERSE_CHARGE_KINDS,
    ],
    TRANSACTION_FALLBACK_DESCRIPTION,
    TRANSACTION_METHODS: [...TRANSACTION_METHODS],
    VAT_RUTA_LABELS: Object.entries(VAT_RUTA_LABELS),
  };
}

type Descriptor = { nullable: boolean; kinds: string[]; literals: string[] };

function describe(checker: ts.TypeChecker, type: ts.Type): Descriptor {
  const parts = type.isUnion() ? type.types : [type];
  const kinds = new Set<string>();
  const literals = new Set<string>();
  const bools = new Set<string>();
  let nullable = false;
  for (const t of parts) {
    const f = t.flags;
    if (f & ts.TypeFlags.Null) nullable = true;
    else if (
      f &
      (ts.TypeFlags.Undefined | ts.TypeFlags.Void | ts.TypeFlags.Never)
    )
      continue;
    else if (t.isStringLiteral()) literals.add(JSON.stringify(t.value));
    else if (t.isNumberLiteral()) literals.add(JSON.stringify(t.value));
    else if (f & ts.TypeFlags.BooleanLiteral)
      bools.add(checker.typeToString(t));
    else if (f & (ts.TypeFlags.String | ts.TypeFlags.TemplateLiteral))
      kinds.add("string");
    else if (f & ts.TypeFlags.Number) kinds.add("number");
    else if (f & ts.TypeFlags.Boolean) kinds.add("boolean");
    else if (
      f &
      (ts.TypeFlags.Any | ts.TypeFlags.Unknown | ts.TypeFlags.TypeParameter)
    )
      kinds.add("any");
    else if (checker.isArrayType(t) || checker.isTupleType(t))
      kinds.add("array");
    else if (f & ts.TypeFlags.Object || f & ts.TypeFlags.Intersection)
      kinds.add("object");
    else kinds.add(`other:${checker.typeToString(t)}`);
  }
  if (bools.size === 2) kinds.add("boolean");
  else for (const b of bools) literals.add(b);
  return { nullable, kinds: [...kinds].sort(), literals: [...literals].sort() };
}

/** Every exported type of a types file (src/types/index.ts unless given, src/types/skatteverket.ts for
 * platform.api.08): `{props}` for an object type (inherited keys included), else the union's descriptor. */
export function typeShapes(path = "src/types/index.ts"): unknown {
  const root = process.cwd();
  const file = resolve(root, path);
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
  if (!source) throw new Error(`${path} not found`);
  const moduleSymbol = checker.getSymbolAtLocation(source);
  if (!moduleSymbol) throw new Error("no module symbol");
  const out: Record<string, unknown> = {};
  for (const symbol of checker.getExportsOfModule(moduleSymbol)) {
    const isInterface = !!(symbol.flags & ts.SymbolFlags.Interface);
    if (!(symbol.flags & (ts.SymbolFlags.TypeAlias | ts.SymbolFlags.Interface)))
      continue;
    const type = checker.getDeclaredTypeOfSymbol(symbol);
    const isObject =
      isInterface ||
      (!type.isUnion() &&
        !!(type.flags & (ts.TypeFlags.Object | ts.TypeFlags.Intersection)) &&
        checker.getPropertiesOfType(type).length > 0);
    if (isObject) {
      const props: Record<string, unknown> = {};
      for (const prop of checker.getPropertiesOfType(type)) {
        props[prop.name] = {
          optional: !!(prop.flags & ts.SymbolFlags.Optional),
          ...describe(checker, checker.getTypeOfSymbol(prop)),
        };
      }
      out[symbol.name] = { props };
    } else {
      out[symbol.name] = describe(checker, type);
    }
  }
  return out;
}
