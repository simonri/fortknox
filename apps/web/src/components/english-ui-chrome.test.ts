/**
 * Port of Accounted's src/components/__tests__/english-ui-chrome.test.ts (web_shell.delta.01).
 *
 * crm#1356: a customer using Accounted in English met Swedish text all over
 * the app, written straight into the components instead of read from the
 * catalogue. These render the components that now read it, under the English
 * catalogue, and read the HTML a browser would get: no visible text,
 * placeholder, title or aria-label may look Swedish by the rule check:guards
 * applies to the source (scripts/checks/swedish-ui-literal.mjs). Under the
 * Swedish catalogue the same components keep their Swedish text.
 *
 * Components these render but do not own (dialog, card shell, voucher lines
 * table, row editor, support link) are stubbed to pass their children and
 * props through, so the text judged here is the component's own.
 *
 * Fortknox: the surfaces are other modules' components. Each is loaded through import.meta.glob, so a surface whose
 * component has not been ported runs once it lands; one ported at the previous pin, still with Swedish literals,
 * is listed in AT_PREVIOUS_PIN and runs once its owner's delta chunk brings it to the f55bc8614 pin (FOLLOWUPS).
 * The rendering helper (Accounted's tests/i18n-render.ts, platform.knowledge.03) and the Swedish-text rule
 * (looksSwedish of scripts/checks/swedish-ui-literal.mjs) are copied here as the test's own fixtures.
 */
import {
  type ComponentProps,
  createElement,
  type ReactElement,
  type ReactNode,
} from "react";
import { renderToString } from "react-dom/server";
import { IntlProvider } from "use-intl";
import { describe, expect, it, vi } from "vitest";
import en from "@/messages/en.json";
import sv from "@/messages/sv.json";
import { ownerAtPin } from "@/routes/_app/-source-pins";

type Children = { children?: ReactNode };

// vi.mock factories are hoisted above this file's declarations: each builds
// its own pass-through.
vi.mock("@fortknox/ui/components/dialog", () => {
  const pass = ({ children }: Children) => createElement("div", null, children);
  return {
    Dialog: ({ open, children }: Children & { open: boolean }) =>
      open ? createElement("div", null, children) : null,
    DialogContent: pass,
    DialogHeader: pass,
    DialogTitle: pass,
    DialogDescription: pass,
    DialogFooter: pass,
  };
});
vi.mock("@/components/ui/attn-line", () => ({
  AttnLine: ({ children }: Children) => createElement("div", null, children),
}));
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: () => {} }),
}));
vi.mock("@/components/ui/support-link", () => ({
  SupportLink: ({ children }: Children) =>
    createElement("span", null, children),
  SUPPORT_EMAIL: "support@example.com",
}));
vi.mock("@/components/ui/account-number", () => ({
  AccountNumber: ({ number }: { number: string }) =>
    createElement("span", null, number),
}));
vi.mock("@/components/bookkeeping/VoucherLinesTable", () => ({
  VoucherLinesTable: () => null,
}));
vi.mock("@/components/import/OpeningBalanceRowEditor", () => ({
  default: () => null,
}));
vi.mock("@/components/import/ImportNotices", () => ({
  ImportNotices: () => null,
}));
vi.mock("@/components/extensions/ExtensionWorkspaceShell", () => ({
  default: ({ children }: Children) => createElement("div", null, children),
}));
vi.mock("@/components/extensions/shared/EmptyExtensionState", () => ({
  default: ({ title, description }: { title: string; description: string }) =>
    createElement(
      "div",
      null,
      createElement("h2", null, title),
      createElement("p", null, description),
    ),
}));
vi.mock("@/lib/extensions/workspace-registry", () => ({
  getWorkspaceComponent: () => null,
}));
vi.mock("@/lib/reference-data/invalidate", () => ({
  invalidateReferenceData: async () => {},
}));
vi.mock("@/lib/reference-data/hooks", () => ({
  useDimensions: () => ({ dimensions: [], isLoading: false, error: null }),
}));
vi.mock("@/components/import/register-review-fields", () => ({
  useCustomerReviewFields: () => [],
  useSupplierReviewFields: () => [],
  useArticleReviewFields: () => [],
}));

const Provider = IntlProvider as (
  props: Omit<ComponentProps<typeof IntlProvider>, "children">,
) => ReturnType<typeof IntlProvider>;

const CATALOGUES = { sv, en } as const;

/** tests/i18n-render.ts renderInLocale: a missing key or a broken ICU argument fails the test. */
function renderInLocale(element: ReactElement, locale: "sv" | "en"): string {
  return renderToString(
    createElement(
      Provider,
      {
        locale,
        messages: CATALOGUES[locale],
        timeZone: "Europe/Stockholm",
        onError: (error) => {
          throw error;
        },
      },
      element,
    ),
  );
}

const ENTITIES: Record<string, string> = {
  amp: "&",
  quot: '"',
  "#x27": "'",
  "#39": "'",
  lt: "<",
  gt: ">",
  nbsp: " ",
};

/** tests/i18n-render.ts visibleText: every text node and every placeholder, title, aria-label and alt in the HTML. */
function visibleText(html: string): string[] {
  const decode = (s: string) =>
    s.replace(
      /&(#x27|#39|amp|quot|lt|gt|nbsp);/g,
      (_, e: string) => ENTITIES[e],
    );
  const attributes = [
    ...html.matchAll(/\s(?:placeholder|title|aria-label|alt)="([^"]*)"/g),
  ].map((m) => m[1]);
  const text = html.replace(/<[^>]*>/g, "\n").split("\n");
  return [...text, ...attributes]
    .map((s) => decode(s).replace(/\s+/g, " ").trim())
    .filter(Boolean);
}

const SWEDISH_LETTERS = /[åäöÅÄÖ]/;
const SWEDISH_WORDS =
  /(?:^|[^\p{L}\p{N}_])(?:och|eller|inte|ej|alla|att|som|ska|ingen|inga|konto|konton|sida|sidan|visar|av|kunde|finns|spara|avbryt)(?=$|[^\p{L}\p{N}_])/iu;
const CODE_TOKEN = /^\S*[./:_#@=\\]\S*$/;

/** scripts/checks/swedish-ui-literal.mjs looksSwedish: true when `text` reads as Swedish prose rather than code or English. */
function looksSwedish(text: string): boolean {
  const trimmed = text.trim();
  if (!/\p{L}{2}/u.test(trimmed) || CODE_TOKEN.test(trimmed)) return false;
  return SWEDISH_LETTERS.test(trimmed) || SWEDISH_WORDS.test(trimmed);
}

type AnyModule = Record<string, any>;
const MODULES = import.meta.glob<AnyModule>(
  [
    "./bookkeeping/CreatePeriodDialog.tsx",
    "./ui/extraction-status.tsx",
    "./system/AppErrorBoundary.tsx",
    "./reports/Ink2FilingHelp.tsx",
    "./reports/DeclarationRutaRow.tsx",
    "./import/OpeningBalanceEditStep.tsx",
    "./dimensions/DimensionCombobox.tsx",
    "./extensions/ExtensionWorkspaceLoader.tsx",
    "./onboarding/journey/JourneyTrack.tsx",
    "./bookkeeping/JournalEntryReviewContent.tsx",
    "./import/register-import-config.tsx",
  ],
  { eager: true },
);

/**
 * Components ported at the previous pin whose owner's delta chunk (named) has not yet replaced their Swedish
 * literals with catalogue reads, and a throwing stub (OpeningBalanceEditStep): their surfaces wait for it and run once that chunk closes (ownerAtPin).
 */
const AT_PREVIOUS_PIN = new Map<string, string>([
  ["./bookkeeping/CreatePeriodDialog.tsx", "bookkeeping.delta.05"],
  ["./ui/extraction-status.tsx", "web_shell.delta.02"],
  ["./system/AppErrorBoundary.tsx", "web_shell.delta.02"],
  ["./dimensions/DimensionCombobox.tsx", "ledger.delta.01"],
  ["./extensions/ExtensionWorkspaceLoader.tsx", "integrations_core.delta.01"],
  ["./bookkeeping/JournalEntryReviewContent.tsx", "bookkeeping.delta.06"],
  ["./import/OpeningBalanceEditStep.tsx", "import_export.web.03"],
]);

const noop = () => {};

/** A surface: its component's file, and the element built from that module. */
type Surface = [
  string,
  string,
  (mod: AnyModule, renderLocale: "sv" | "en") => ReactElement,
];

const REGISTER_IMPORT_CONFIG = "./import/register-import-config.tsx";

function RegisterColumns({
  entity,
}: {
  entity: "customers" | "suppliers" | "articles";
}) {
  const { useRegisterImportConfig } = MODULES[REGISTER_IMPORT_CONFIG];
  const config = useRegisterImportConfig(entity) as {
    columnSpecs: { key: string; label: string }[];
  };
  return createElement(
    "ul",
    null,
    config.columnSpecs.map((spec) =>
      createElement("li", { key: spec.key }, spec.label),
    ),
  );
}

// Fixtures with English-neutral names, so whatever reads as Swedish is the UI's.
const SURFACES: Surface[] = [
  [
    "the dialog that creates a missing fiscal year",
    "./bookkeeping/CreatePeriodDialog.tsx",
    (mod) =>
      createElement(mod.default, {
        open: true,
        onOpenChange: noop,
        entryDate: "2025-03-14",
        periods: [],
        onCreated: noop,
      }),
  ],
  ...(["running", "succeeded", "unsupported", "failed"] as const).map(
    (status): Surface => [
      `the document reading status: ${status}`,
      "./ui/extraction-status.tsx",
      (mod) => createElement(mod.default, { status }),
    ],
  ),
  [
    "the document reading status: slow",
    "./ui/extraction-status.tsx",
    (mod) =>
      createElement(mod.default, { status: "running", elapsedMs: 9_000 }),
  ],
  [
    "the app-wide error fallback",
    "./system/AppErrorBoundary.tsx",
    (mod) =>
      createElement(mod.AppErrorBoundary, {
        error: new Error("boom"),
        scope: "test",
      }),
  ],
  [
    "the INK2 filing help",
    "./reports/Ink2FilingHelp.tsx",
    (mod) => createElement(mod.Ink2FilingHelp),
  ],
  [
    "a declaration row with its accounts",
    "./reports/DeclarationRutaRow.tsx",
    (mod) =>
      createElement(
        "table",
        null,
        createElement(
          "tbody",
          null,
          createElement(mod.DeclarationRutaRow, {
            code: "7410",
            label: "Net sales",
            amount: 1200,
            accounts: [
              { accountNumber: "3001", accountName: "Sales", amount: 1000 },
              { accountNumber: "3002", accountName: "Sales", amount: 200 },
            ],
          }),
        ),
      ),
  ],
  [
    "the opening balance edit step",
    "./import/OpeningBalanceEditStep.tsx",
    (mod) =>
      createElement(mod.default, {
        rows: [],
        onContinue: noop,
        onBack: noop,
      }),
  ],
  [
    "a dimension value picker",
    "./dimensions/DimensionCombobox.tsx",
    (mod) =>
      createElement(mod.default, {
        sieDimNo: "1",
        value: null,
        onChange: noop,
      }),
  ],
  [
    "an extension without a view of its own",
    "./extensions/ExtensionWorkspaceLoader.tsx",
    (mod) =>
      createElement(mod.default, {
        sector: "general",
        slug: "example",
        definition: { name: "Example" },
        userId: "user-1",
      }),
  ],
  [
    "the onboarding journey with a station done",
    "./onboarding/journey/JourneyTrack.tsx",
    (mod) =>
      createElement(mod.default, {
        stations: [
          { label: "Company", answer: "Example AB" },
          { label: "Bank" },
        ],
        active: 1,
        onJump: noop,
      }),
  ],
  [
    "the review of a voucher before it is posted",
    "./bookkeeping/JournalEntryReviewContent.tsx",
    (mod) =>
      createElement(mod.JournalEntryReviewContent, {
        periodName: "2025",
        entryDate: "2025-03-14",
        description: "Office supplies",
        notes: "Paid by card",
        voucherSeries: "A",
        lines: [],
        attachmentCount: 2,
      }),
  ],
  ...(["customers", "suppliers", "articles"] as const).map(
    (entity): Surface => [
      `the file columns to map for ${entity}`,
      REGISTER_IMPORT_CONFIG,
      () => createElement(RegisterColumns, { entity }),
    ],
  ),
];

function ready(file: string): boolean {
  const owner = AT_PREVIOUS_PIN.get(file);
  return file in MODULES && (owner === undefined || ownerAtPin(owner));
}

function render([, file, build]: Surface, locale: "sv" | "en"): string {
  const element = build(MODULES[file], locale);
  // The error fallback shows once the one automatic reload has been used;
  // without a window (the server render) it renders nothing. Only that
  // component reads this stub: others probe a real window when one exists.
  if (file === "./system/AppErrorBoundary.tsx") {
    vi.stubGlobal("window", {
      location: { pathname: "/x", href: "http://localhost/x" },
      sessionStorage: { getItem: () => "1", setItem: () => {} },
    });
    try {
      return renderInLocale(element, locale);
    } finally {
      vi.unstubAllGlobals();
    }
  }
  return renderInLocale(element, locale);
}

describe("English chrome (crm#1356)", () => {
  for (const surface of SURFACES) {
    it.skipIf(!ready(surface[1]))(
      `${surface[0]} reads nothing Swedish under the English catalogue`,
      () => {
        const text = visibleText(render(surface, "en"));
        expect(text.length).toBeGreaterThan(0);
        expect(text.filter(looksSwedish)).toEqual([]);
      },
    );
  }

  for (const surface of SURFACES) {
    it.skipIf(!ready(surface[1]))(
      `${surface[0]} reads its own words under the Swedish catalogue`,
      () => {
        expect(visibleText(render(surface, "sv"))).not.toEqual(
          visibleText(render(surface, "en")),
        );
      },
    );
  }

  const said: [string, string][] = [
    [
      "./bookkeeping/CreatePeriodDialog.tsx",
      "Det finns inget räkenskapsår som täcker datumet 2025-03-14. Skapa ett nytt nedan.",
    ],
    [
      "./ui/extraction-status.tsx",
      "Kunde inte läsa automatiskt: fyll i manuellt",
    ],
    ["./reports/Ink2FilingHelp.tsx", "Skatteverkets filöverföringstjänst"],
    ["./system/AppErrorBoundary.tsx", "Något gick fel"],
    ["./import/register-import-config.tsx", "Typ (vara/tjänst)"],
  ];
  it.skipIf(!said.every(([file]) => ready(file)))(
    "says the Swedish it said before",
    () => {
      const text = (surface: Surface) =>
        visibleText(render(surface, "sv")).join(" | ");
      const surfaceOf = (file: string, name?: string) =>
        SURFACES.find(
          (s) => s[1] === file && (!name || s[0] === name),
        ) as Surface;
      expect(text(surfaceOf(said[0][0]))).toContain(said[0][1]);
      expect(
        text(surfaceOf(said[1][0], "the document reading status: failed")),
      ).toContain(said[1][1]);
      expect(text(surfaceOf(said[2][0]))).toContain(said[2][1]);
      expect(text(surfaceOf(said[3][0]))).toContain(said[3][1]);
      expect(
        text(surfaceOf(said[4][0], "the file columns to map for articles")),
      ).toContain(said[4][1]);
    },
  );
});
