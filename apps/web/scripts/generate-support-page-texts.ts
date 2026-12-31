/**
 * Support page texts generator
 *
 * The support assistant (src/lib/agent/support in Accounted, api.agent here) answers "where do I do
 * this?". The menu map tells it which pages exist; this index tells it what
 * is written on each of them: the labels, buttons and help texts the page and
 * the components it renders take from the message files.
 *
 * Nothing here is written for the assistant. The index is derived from the
 * source: every route file under src/routes/_app, the files it imports, and
 * the message keys those files read through useTranslations/getTranslations.
 * A renamed button or a new dialog reaches the assistant with the next build,
 * because `pnpm dev`, `pnpm build` and the API image's build (deploy.yml) run
 * this script.
 *
 * Writes services/api/src/api/agent/_generated/page-texts.json (not
 * committed), since the assistant is the API's:
 *   files   source files that read messages, relative to src/
 *   keys    per file (same position): the message keys it reads, in source order
 *   roles   per file (same position): what each key is on the page (a button,
 *           a tab, a heading ...), one character per key, where the source shows it
 *   routes  route pattern -> positions in `files`, the page first, then what it
 *           imports, breadth first
 * Only keys are stored, never the texts: the reader (Accounted's
 * page-texts.ts, api.agent.support_inputs) resolves them against the message
 * file of the user's locale.
 *
 * Port of Accounted's scripts/generate-support-page-texts.ts. It reads the
 * syntax tree of Vite's parser (ESTree) instead of the TypeScript compiler's:
 * TypeScript 7 has no compiler API.
 *
 * Usage (from apps/web):
 *   node scripts/generate-support-page-texts.ts          # write the index
 *   node scripts/generate-support-page-texts.ts --stats  # write it and print its size
 */

import fs from "node:fs";
import path from "node:path";
import { type ESTree, parseSync } from "vite";

const SRC = path.resolve(import.meta.dirname, "../src");
const OUTPUT = path.resolve(
  import.meta.dirname,
  "../../../services/api/src/api/agent/_generated/page-texts.json",
);

// ── The index ────────────────────────────────────────────────

export interface PageTextIndex {
  /** Source files that read messages, relative to src/. */
  files: string[];
  /** Per file (same position): the message keys it reads, in source order. */
  keys: string[][];
  /** Per file (same position): what each key is on the page, one character per key of `keys`, `-` where the source does not show it. */
  roles: string[];
  /** Route pattern ("/invoices/[id]") -> positions in `files`: the page first, then what it imports, breadth first. */
  routes: Record<string, number[]>;
}

/**
 * What a text is on the page, as far as the source shows it: the element it
 * is rendered in, the attribute it is given to, or the table it is looked up
 * in. b button, t tab, h heading, f field, p placeholder, c column, m menu
 * item, o option, l link, d help text, s status; the reader has the Swedish
 * words.
 */
export type PageTextRole =
  | "b"
  | "t"
  | "h"
  | "f"
  | "p"
  | "c"
  | "m"
  | "o"
  | "l"
  | "d"
  | "s";

const NO_PAGE_TEXT_ROLE = "-";

/** A message file: nested objects with texts at the leaves. */
export type MessageTree = { [key: string]: string | MessageTree };

/** One message read in a source file: an exact key, or every key that starts with a prefix. */
export interface KeyRef {
  /** Dotted path into the message file: namespace plus key. */
  path: string;
  /** True for t(`status_${x}`): every key under the same parent that starts with the path's last segment. */
  prefix: boolean;
  /** What the text is on the page, where the source shows it (roleOfCall, roleOfName). */
  role?: PageTextRole;
}

/** A read through a key property the file writes no value for: `t(item.labelKey)` with the items imported. */
export interface PropertyRead {
  /** The property the key is read from, e.g. `labelKey`. */
  property: string;
  /** The namespace of the translator that reads it ('' for none). */
  namespace: string;
  role?: PageTextRole;
}

export interface FileAnalysis {
  imports: string[];
  refs: KeyRef[];
  /** Key properties to look for in the modules the file imports (buildPageTextIndex). */
  propertyReads: PropertyRead[];
}

// ── Reading one file ─────────────────────────────────────────

const TRANSLATOR_FACTORIES = new Set(["useTranslations", "getTranslations"]);
const TRANSLATOR_METHODS = new Set(["rich", "markup", "raw", "has"]);

type Node = ESTree.Node;

function isNode(value: unknown): value is Node {
  return (
    typeof value === "object" &&
    value !== null &&
    typeof (value as { type?: unknown }).type === "string"
  );
}

/** A node's children in source order. */
function childrenOf(node: Node): Node[] {
  return Object.values(node)
    .flat()
    .filter(isNode)
    .sort((a, b) => a.start - b.start);
}

function unwrap(node: Node): Node {
  let current = node;
  while (
    current.type === "ParenthesizedExpression" ||
    current.type === "TSAsExpression" ||
    current.type === "TSSatisfiesExpression" ||
    current.type === "TSNonNullExpression" ||
    current.type === "ChainExpression" ||
    current.type === "AwaitExpression"
  ) {
    current =
      current.type === "AwaitExpression"
        ? current.argument
        : current.expression;
  }
  return current;
}

/** The text of a string literal, or of a template without placeholders. */
function literalText(node: Node): string | undefined {
  if (node.type === "Literal")
    return typeof node.value === "string" ? node.value : undefined;
  if (node.type === "TemplateLiteral" && node.expressions.length === 0)
    return node.quasis[0].value.cooked ?? undefined;
  return undefined;
}

/** The name of a `name: value` property; undefined for a computed one, a shorthand, a method or a spread. */
function propertyName(property: Node): string | undefined {
  if (!isPropertyAssignment(property) || property.computed) return undefined;
  return property.key.type === "Identifier"
    ? property.key.name
    : literalText(property.key);
}

function isPropertyAssignment(node: Node): node is ESTree.ObjectProperty {
  return (
    node.type === "Property" &&
    node.kind === "init" &&
    !node.method &&
    !node.shorthand
  );
}

/** The property of `object.property`; undefined for `object[key]` and everything else. */
function accessedProperty(node: Node): string | undefined {
  return node.type === "MemberExpression" &&
    !node.computed &&
    node.property.type === "Identifier"
    ? node.property.name
    : undefined;
}

// ── What a text is on the page ───────────────────────────────

/** The element a text is rendered in, or given to as a prop, and what that makes it. */
const TAG_ROLES: Record<string, PageTextRole> = {
  Button: "b",
  button: "b",
  SplitButton: "b",
  TabsTrigger: "t",
  SegmentedControl: "t",
  h1: "h",
  h2: "h",
  h3: "h",
  h4: "h",
  DialogTitle: "h",
  SheetTitle: "h",
  CardTitle: "h",
  PageHeader: "h",
  SettingsSectionHeader: "h",
  Label: "f",
  label: "f",
  FormLabel: "f",
  SettingsRow: "f",
  th: "c",
  TableHead: "c",
  DropdownMenuItem: "m",
  ContextMenuItem: "m",
  CommandItem: "m",
  option: "o",
  SelectItem: "o",
  Link: "l",
  a: "l",
  DialogDescription: "d",
  HelpPopover: "d",
  SettingsRowNote: "d",
};

/** Attributes that carry an explanation of the element, whatever the element is. */
const HELP_ATTRIBUTES = new Set([
  "description",
  "help",
  "helpText",
  "hint",
  "tooltip",
]);

/** How many elements up from a text its role is looked for: a button's text often sits in a span inside it. */
const ROLE_LOOKUP_DEPTH = 3;

function tagName(element: ESTree.JSXElement): string | undefined {
  const tag = element.openingElement.name;
  if (tag.type === "JSXIdentifier") return tag.name;
  return tag.type === "JSXMemberExpression" ? tag.property.name : undefined;
}

/**
 * What a translator call's text is, from where the call sits: a placeholder
 * attribute, or the nearest element (up to three levels) that has a role of
 * its own. Undefined when the source does not show it, which is common and
 * fine: the assistant is told that a text without a role has none it may name.
 */
function roleOfCall(ancestors: readonly Node[]): PageTextRole | undefined {
  let elements = 0;
  // The attribute the text is given to, when it is not rendered as a child.
  let attribute: string | undefined;
  for (const node of [...ancestors].reverse()) {
    if (node.type === "JSXAttribute") {
      const name =
        node.name.type === "JSXIdentifier"
          ? node.name.name
          : node.name.name.name;
      if (name === "placeholder") return "p";
      if (HELP_ATTRIBUTES.has(name)) return "d";
      attribute ??= name;
    }
    if (node.type === "JSXElement") {
      const role = TAG_ROLES[tagName(node) ?? ""];
      if (role) {
        // A title on anything but a heading is its tooltip, and the name of a
        // group of tabs is not a tab.
        if (attribute === "title" && role !== "h") return "d";
        if (attribute === "aria-label" && role === "t") return undefined;
        return role;
      }
      elements++;
      attribute = undefined;
      if (elements >= ROLE_LOOKUP_DEPTH) return undefined;
    }
    if (node.type === "FunctionDeclaration") return undefined;
  }
  return undefined;
}

/** What the name of a lookup table or of a key property says its texts are: TAB_LABEL_KEYS, columnKey. */
function roleOfName(name: string): PageTextRole | undefined {
  if (/tab/i.test(name)) return "t";
  if (/column|header/i.test(name)) return "c";
  if (/status|state|chip|badge/i.test(name)) return "s";
  if (/placeholder/i.test(name)) return "p";
  if (/title|heading/i.test(name)) return "h";
  return undefined;
}

const KEY_LIKE = /^[A-Za-z][\w.]*$/;

/** Every text value inside an object or array literal, nested ones included, in source order; never a property name. */
function literalValues(node: Node, found: string[] = []): string[] {
  const value = unwrap(node);
  const text = literalText(value);
  if (text !== undefined) {
    if (KEY_LIKE.test(text)) found.push(text);
  } else if (value.type === "ArrayExpression") {
    for (const element of value.elements)
      if (element) literalValues(element, found);
  } else if (value.type === "ObjectExpression") {
    for (const property of value.properties) {
      if (isPropertyAssignment(property)) literalValues(property.value, found);
    }
  }
  return found;
}

/** The variable a key expression starts from: TAB_LABEL_KEYS in `TAB_LABEL_KEYS[tab]`, col in `col.labelKey`. */
function rootIdentifier(node: Node): string | undefined {
  let current = unwrap(node);
  while (current.type === "MemberExpression") current = unwrap(current.object);
  return current.type === "Identifier" ? current.name : undefined;
}

/**
 * The namespace a translator is created with: `useTranslations('invoices')`,
 * `await getTranslations('invoices')`, `getTranslations({ namespace: 'x' })`.
 * '' for no namespace, null for one that is not a literal, undefined when the
 * expression creates no translator.
 */
function translatorNamespace(init: Node): string | null | undefined {
  const call = unwrap(init);
  if (call.type !== "CallExpression" || call.callee.type !== "Identifier")
    return undefined;
  if (!TRANSLATOR_FACTORIES.has(call.callee.name)) return undefined;
  const arg = call.arguments[0];
  if (!arg) return "";
  const text = literalText(arg);
  if (text !== undefined) return text;
  if (arg.type === "ObjectExpression") {
    for (const property of arg.properties) {
      if (
        !isPropertyAssignment(property) ||
        propertyName(property) !== "namespace"
      )
        continue;
      return literalText(property.value) ?? null;
    }
    return "";
  }
  return null;
}

/** The keys a translator call names: one literal, both arms of a conditional, or a template's fixed start. */
function keysOfArgument(
  arg: Node | undefined,
): Array<{ key: string; prefix: boolean }> {
  if (!arg) return [];
  const node = unwrap(arg);
  const text = literalText(node);
  if (text !== undefined) return [{ key: text, prefix: false }];
  if (node.type === "TemplateLiteral") {
    const start = node.quasis[0].value.cooked;
    return start ? [{ key: start, prefix: true }] : [];
  }
  if (node.type === "ConditionalExpression")
    return [
      ...keysOfArgument(node.consequent),
      ...keysOfArgument(node.alternate),
    ];
  return [];
}

function isFunctionScope(node: Node): boolean {
  return (
    node.type === "FunctionDeclaration" ||
    node.type === "FunctionExpression" ||
    node.type === "ArrowFunctionExpression"
  );
}

function parse(fileName: string, text: string): ESTree.Program {
  const { program, errors } = parseSync(fileName, text, {
    lang: fileName.endsWith(".tsx") ? "tsx" : "ts",
    preserveParens: false,
  });
  if (errors.length > 0) throw new Error(`${fileName}: ${errors[0].message}`);
  return program;
}

/** A file's lookup tables (variable -> the texts of its literal) and key properties (property -> the keys written for it). */
function tablesAndKeyProperties(program: Node): {
  tables: Map<string, string[]>;
  keyProperties: Map<string, string[]>;
} {
  const tables = new Map<string, string[]>();
  const keyProperties = new Map<string, string[]>();
  const collect = (node: Node) => {
    if (
      node.type === "VariableDeclarator" &&
      node.id.type === "Identifier" &&
      node.init
    ) {
      const value = unwrap(node.init);
      if (
        value.type === "ObjectExpression" ||
        value.type === "ArrayExpression"
      ) {
        tables.set(node.id.name, literalValues(value));
      }
    }
    const name = propertyName(node);
    if (name !== undefined && isPropertyAssignment(node)) {
      const text = literalText(unwrap(node.value));
      if (text !== undefined && KEY_LIKE.test(text)) {
        const values = keyProperties.get(name) ?? [];
        values.push(text);
        keyProperties.set(name, values);
      }
    }
    childrenOf(node).forEach(collect);
  };
  collect(program);
  return { tables, keyProperties };
}

/** The key properties one module writes: what a file that imports it may read through `t(item.labelKey)`. */
function keyPropertiesOfSource(
  fileName: string,
  text: string,
): Map<string, string[]> {
  return tablesAndKeyProperties(parse(fileName, text)).keyProperties;
}

/**
 * What one source file imports and which messages it reads.
 *
 * A translator is followed by its variable name inside the function that
 * declares it (and the functions nested in it), so two components in one file
 * that both call theirs `t` keep their own namespaces. A translator handed to
 * another file as an argument is not followed there: that file's reads are
 * missed, which costs the index a few labels and never adds a wrong one.
 *
 * A key that is not written at the call is followed one step, inside the
 * file: `t(TAB_LABEL_KEYS[tab])` reads every text value of the table
 * TAB_LABEL_KEYS, and `t(column.labelKey)` every `labelKey: '...'` the file
 * writes. Tabs, columns and statuses are commonly labelled this way, and
 * without the step the index held a page's group headings and not its tabs.
 * A key property the file writes no value for (`t(item.labelKey)` with the
 * items built in a module it imports, as the report list is) is reported in
 * `propertyReads`: buildPageTextIndex looks for it one step further, in the
 * modules the file imports. A table variable imported from another file is
 * not followed.
 */
export function analyseSource(fileName: string, text: string): FileAnalysis {
  const program = parse(fileName, text);
  const imports: string[] = [];
  const refs: KeyRef[] = [];
  const propertyReads: PropertyRead[] = [];
  const scopes: Array<Map<string, string>> = [new Map()];

  // The file's lookup tables and key properties, read before the calls are:
  // a table is usually declared above the component that reads it, but need
  // not be.
  const { tables, keyProperties } = tablesAndKeyProperties(program);

  /** The keys a call reads through a table or a key property of this file. */
  const lookedUpKeys = (
    arg: Node | undefined,
  ): { keys: string[]; role?: PageTextRole; property?: string } => {
    if (!arg) return { keys: [] };
    const expression = unwrap(arg);
    const root = rootIdentifier(expression);
    const table = root ? tables.get(root) : undefined;
    if (root && table && expression.type !== "Identifier")
      return { keys: table, role: roleOfName(root) };
    const property = accessedProperty(expression);
    if (property === undefined) return { keys: [] };
    return {
      keys: keyProperties.get(property) ?? [],
      role: roleOfName(property),
      property,
    };
  };

  const bind = (name: Node, init: Node) => {
    const scope = scopes[scopes.length - 1];
    if (name.type === "Identifier") {
      const ns = translatorNamespace(init);
      if (typeof ns === "string") scope.set(name.name, ns);
      return;
    }
    // const [t, tCommon] = await Promise.all([getTranslations('a'), getTranslations('b')])
    if (name.type !== "ArrayPattern") return;
    const call = unwrap(init);
    if (call.type !== "CallExpression") return;
    const list = call.arguments[0];
    if (list?.type !== "ArrayExpression") return;
    name.elements.forEach((element, index) => {
      const item = list.elements[index];
      if (element?.type !== "Identifier" || !item) return;
      const ns = translatorNamespace(item);
      if (typeof ns === "string") scope.set(element.name, ns);
    });
  };

  const namespaceOf = (name: string): string | undefined => {
    for (let i = scopes.length - 1; i >= 0; i--) {
      const ns = scopes[i].get(name);
      if (ns !== undefined) return ns;
    }
    return undefined;
  };

  /** The variable a call translates through: t in `t('x')` and in `t.rich('x')`. */
  const translatorOf = (callee: Node): string | undefined => {
    if (callee.type === "Identifier") return callee.name;
    const method = accessedProperty(callee);
    if (method === undefined || !TRANSLATOR_METHODS.has(method))
      return undefined;
    const { object } = callee as ESTree.MemberExpression;
    return object.type === "Identifier" ? object.name : undefined;
  };

  const ancestors: Node[] = [];

  const readCall = (node: ESTree.CallExpression) => {
    const translator = translatorOf(node.callee);
    const ns = translator ? namespaceOf(translator) : undefined;
    if (ns === undefined) return;
    const pathOf = (key: string) => (ns ? `${ns}.${key}` : key);
    const role = roleOfCall(ancestors);
    const written = keysOfArgument(node.arguments[0]);
    for (const { key, prefix } of written) {
      refs.push({ path: pathOf(key), prefix, ...(role ? { role } : {}) });
    }
    if (written.length > 0) return;
    const looked = lookedUpKeys(node.arguments[0]);
    const tableRole = looked.role ?? role;
    for (const key of looked.keys) {
      refs.push({
        path: pathOf(key),
        prefix: false,
        ...(tableRole ? { role: tableRole } : {}),
      });
    }
    // Nothing written for the property here: the items come from a module this file imports.
    if (looked.property && looked.keys.length === 0) {
      propertyReads.push({
        property: looked.property,
        namespace: ns,
        ...(tableRole ? { role: tableRole } : {}),
      });
    }
  };

  const visit = (node: Node) => {
    if (node.type === "ImportDeclaration") {
      if (node.importKind !== "type") imports.push(node.source.value);
      return;
    }
    if (
      node.type === "ExportAllDeclaration" ||
      (node.type === "ExportNamedDeclaration" && node.source)
    ) {
      if (node.exportKind !== "type" && node.source)
        imports.push(node.source.value);
      return;
    }
    if (node.type === "VariableDeclarator" && node.init)
      bind(node.id, node.init);
    if (node.type === "ImportExpression") {
      const specifier = literalText(node.source);
      if (specifier !== undefined) imports.push(specifier);
    }
    if (node.type === "CallExpression") readCall(node);

    const scoped = isFunctionScope(node);
    if (scoped) scopes.push(new Map());
    ancestors.push(node);
    childrenOf(node).forEach(visit);
    ancestors.pop();
    if (scoped) scopes.pop();
  };
  visit(program);
  return { imports, refs, propertyReads };
}

// ── Messages ─────────────────────────────────────────────────

function nodeAt(
  messages: MessageTree,
  segments: string[],
): string | MessageTree | undefined {
  let current: string | MessageTree | undefined = messages;
  for (const segment of segments) {
    if (typeof current !== "object" || current === null) return undefined;
    current = current[segment];
  }
  return current;
}

/** The message keys a read stands for: itself when it is a text, or every text under its parent that starts like it. */
export function expandKeyRef(ref: KeyRef, messages: MessageTree): string[] {
  const segments = ref.path.split(".");
  if (!ref.prefix)
    return typeof nodeAt(messages, segments) === "string" ? [ref.path] : [];
  const start = segments[segments.length - 1];
  const parentSegments = segments.slice(0, -1);
  const parent = nodeAt(messages, parentSegments);
  if (typeof parent !== "object" || parent === null) return [];
  return Object.keys(parent)
    .filter((key) => key.startsWith(start) && typeof parent[key] === "string")
    .map((key) => [...parentSegments, key].join("."));
}

// ── Following imports ────────────────────────────────────────

/**
 * Files whose texts would be noise on every page: the generic controls (their
 * "Stäng" and "Avbryt"), the icons, the built-in chat and the support dialog
 * itself.
 */
const NOT_FOLLOWED = [
  "components/ui/",
  "components/icons",
  "components/agent/",
  "components/support/",
];

export function isFollowed(relative: string): boolean {
  if (relative.includes("__tests__/") || /\.test\.tsx?$/.test(relative))
    return false;
  return !NOT_FOLLOWED.some((prefix) => relative.startsWith(prefix));
}

/** A plain module (no JSX) outside the pages and components: read only when it creates a translator. */
function isLeafUnlessTranslating(relative: string): boolean {
  return (
    relative.endsWith(".ts") &&
    !relative.startsWith("routes/") &&
    !relative.startsWith("components/")
  );
}

export interface SourceReader {
  /** The text of a file relative to src/, or null when there is none. */
  read: (relative: string) => string | null;
}

const CANDIDATE_SUFFIXES = ["", ".ts", ".tsx", "/index.ts", "/index.tsx"];

/** The file under src/ an import names, or null for a package, a style sheet, a JSON file or a path outside src/. */
export function resolveImport(
  from: string,
  specifier: string,
  reader: SourceReader,
): string | null {
  let base: string;
  if (specifier.startsWith("@/")) {
    if (specifier.startsWith("@/tests/")) return null;
    base = specifier.slice(2);
  } else if (specifier.startsWith(".")) {
    base = path.posix.normalize(
      path.posix.join(path.posix.dirname(from), specifier),
    );
    if (base.startsWith("..")) return null;
  } else {
    return null;
  }
  if (/\.(json|css|svg|png|md)$/.test(base)) return null;
  for (const suffix of CANDIDATE_SUFFIXES) {
    const candidate = base + suffix;
    if (!/\.tsx?$/.test(candidate)) continue;
    if (reader.read(candidate) !== null) return candidate;
  }
  return null;
}

/** The pages among the files under src/routes/_app: no test, no `-helper`, and no layout of the routes in the folder of its name. */
export function pagesOf(files: string[]): string[] {
  return files.filter((file) => {
    if (
      !file.endsWith(".tsx") ||
      file.endsWith(".test.tsx") ||
      file.split("/").some((s) => s.startsWith("-"))
    )
      return false;
    const folder = `${file.slice(0, -".tsx".length)}/`;
    return !files.some((other) => other.startsWith(folder));
  });
}

/**
 * `routes/_app/invoices/$id/index.tsx` -> `/invoices/[id]`: Accounted's
 * spelling of a pattern, which the reader matches paths against.
 */
export function routeOfPage(relative: string): string {
  const segments = relative
    .replace(/\.tsx$/, "")
    .split("/")
    .slice(1);
  const visible = segments.filter((s) => !s.startsWith("_") && s !== "index");
  return `/${visible.map((s) => (s.startsWith("$") ? `[${s.slice(1)}]` : s)).join("/")}`;
}

/** The layouts between the app's own and the page: they carry the tabs and headings the page sits under. */
function nestedLayouts(page: string, reader: SourceReader): string[] {
  const segments = page.split("/").slice(0, -1);
  const layouts: string[] = [];
  // segments[0] is 'routes', segments[1] '_app'; its layout is the shell, not the page.
  for (let depth = 3; depth <= segments.length; depth++) {
    const candidate = `${segments.slice(0, depth).join("/")}.tsx`;
    if (reader.read(candidate) !== null) layouts.push(candidate);
  }
  return layouts;
}

export function buildPageTextIndex(
  pages: string[],
  reader: SourceReader,
  messages: MessageTree,
): PageTextIndex {
  const analyses = new Map<string, FileAnalysis | null>();
  const keysOfFile = new Map<string, string[]>();
  const rolesOfFile = new Map<string, string>();

  // `t(item.labelKey)` with the items built elsewhere: the keys are the ones
  // the modules this file imports write for that property. One step, and only
  // keys that exist under the translator's namespace survive (expandKeyRef),
  // so another table's `labelKey` in the same module adds nothing.
  const keyPropertiesByFile = new Map<string, Map<string, string[]>>();
  const keyPropertiesOf = (relative: string): Map<string, string[]> => {
    const cached = keyPropertiesByFile.get(relative);
    if (cached) return cached;
    const text = reader.read(relative);
    const found =
      text === null
        ? new Map<string, string[]>()
        : keyPropertiesOfSource(relative, text);
    keyPropertiesByFile.set(relative, found);
    return found;
  };
  const importedPropertyRefs = (
    relative: string,
    analysis: FileAnalysis,
  ): KeyRef[] => {
    if (analysis.propertyReads.length === 0) return [];
    const targets = new Set<string>();
    for (const specifier of analysis.imports) {
      const target = resolveImport(relative, specifier, reader);
      if (target && target !== relative && isFollowed(target))
        targets.add(target);
    }
    const found: KeyRef[] = [];
    for (const read of analysis.propertyReads) {
      for (const target of targets) {
        for (const key of keyPropertiesOf(target).get(read.property) ?? []) {
          found.push({
            path: read.namespace ? `${read.namespace}.${key}` : key,
            prefix: false,
            ...(read.role ? { role: read.role } : {}),
          });
        }
      }
    }
    return found;
  };

  const analyse = (relative: string): FileAnalysis | null => {
    const cached = analyses.get(relative);
    if (cached !== undefined) return cached;
    const text = reader.read(relative);
    let result: FileAnalysis | null = null;
    if (
      text !== null &&
      !(isLeafUnlessTranslating(relative) && !text.includes("Translations("))
    ) {
      result = analyseSource(relative, text);
    }
    analyses.set(relative, result);
    if (result) {
      // A key the file reads twice is listed once, with the first role the
      // source shows for it.
      const roleOfKey = new Map<string, PageTextRole | undefined>();
      for (const ref of [
        ...result.refs,
        ...importedPropertyRefs(relative, result),
      ]) {
        for (const key of expandKeyRef(ref, messages)) {
          if (
            !roleOfKey.has(key) ||
            (roleOfKey.get(key) === undefined && ref.role)
          )
            roleOfKey.set(key, ref.role);
        }
      }
      const keys = [...roleOfKey.keys()];
      keysOfFile.set(relative, keys);
      rolesOfFile.set(
        relative,
        keys.map((key) => roleOfKey.get(key) ?? NO_PAGE_TEXT_ROLE).join(""),
      );
    }
    return result;
  };

  const files: string[] = [];
  const keys: string[][] = [];
  const roles: string[] = [];
  const position = new Map<string, number>();
  const positionOf = (relative: string): number => {
    const known = position.get(relative);
    if (known !== undefined) return known;
    const index = files.length;
    files.push(relative);
    keys.push(keysOfFile.get(relative) ?? []);
    roles.push(rolesOfFile.get(relative) ?? "");
    position.set(relative, index);
    return index;
  };

  const routes: Record<string, number[]> = {};
  for (const page of [...pages].sort()) {
    const route = routeOfPage(page);
    const queue = [page, ...nestedLayouts(page, reader)];
    const visited = new Set(queue);
    const withTexts: number[] = [];
    for (let i = 0; i < queue.length; i++) {
      const current = queue[i];
      const analysis = analyse(current);
      if (!analysis) continue;
      if ((keysOfFile.get(current) ?? []).length > 0)
        withTexts.push(positionOf(current));
      for (const specifier of analysis.imports) {
        const target = resolveImport(current, specifier, reader);
        if (!target || visited.has(target) || !isFollowed(target)) continue;
        visited.add(target);
        queue.push(target);
      }
    }
    if (withTexts.length > 0) routes[route] = withTexts;
  }
  return { files, keys, roles, routes };
}

// ── CLI ──────────────────────────────────────────────────────

function appRouteFiles(): string[] {
  return fs
    .readdirSync(path.join(SRC, "routes", "_app"), {
      recursive: true,
      encoding: "utf8",
    })
    .map((file) =>
      path.posix.join("routes/_app", file.split(path.sep).join("/")),
    );
}

function diskReader(): SourceReader {
  const cache = new Map<string, string | null>();
  return {
    read(relative) {
      const cached = cache.get(relative);
      if (cached !== undefined) return cached;
      let text: string | null = null;
      try {
        const full = path.join(SRC, relative);
        if (fs.statSync(full).isFile()) text = fs.readFileSync(full, "utf8");
      } catch {
        text = null;
      }
      cache.set(relative, text);
      return text;
    },
  };
}

function main() {
  const started = Date.now();
  const messages = JSON.parse(
    fs.readFileSync(path.join(SRC, "messages", "sv.json"), "utf8"),
  ) as MessageTree;
  const pages = pagesOf(appRouteFiles());
  const index = buildPageTextIndex(pages, diskReader(), messages);
  fs.mkdirSync(path.dirname(OUTPUT), { recursive: true });
  const json = `${JSON.stringify(index)}\n`;
  fs.writeFileSync(OUTPUT, json);

  const routeCount = Object.keys(index.routes).length;
  console.log(
    `Support page texts: ${routeCount} pages, ${index.files.length} files, ${Math.round(json.length / 1024)} kB (${Date.now() - started} ms)`,
  );
  if (process.argv.includes("--stats")) {
    const sizes = Object.entries(index.routes)
      .map(([route, positions]) => ({
        route,
        files: positions.length,
        keys: new Set(positions.flatMap((p) => index.keys[p])).size,
      }))
      .sort((a, b) => b.keys - a.keys);
    for (const row of sizes.slice(0, 15))
      console.log(`  ${row.keys} keys, ${row.files} files  ${row.route}`);
    console.log(`  pages without any text: ${pages.length - routeCount}`);
  }
}

// Only run when invoked directly (not when imported by tests).
if (import.meta.main) {
  main();
}
