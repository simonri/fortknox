// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { RouteComponent } from "@tanstack/react-router";
import { act, cleanup, render, waitFor } from "@testing-library/react";
import { Suspense } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ExplicitRule } from "@/lib/agent-context/ledger-context";
import type { RulesPicture } from "@/lib/agent-context/rules-picture";
import en from "@/messages/en.json";
import sv from "@/messages/sv.json";

// Port of Accounted's src/app/(dashboard)/rules/__tests__/page.test.ts: /rules with and without the agent picture
// (AGENT_PICTURE_COMPANY_IDS). With it, one sentence above the list says how the company books, and the rules the
// company set itself are listed under the list when it has any, never a row a booking learned; without it the page
// is the list and the blocks alone, and reads nothing for either.
//
// Fortknox: the page is a route component, so the cases render it and read the parts off the DOM (the TS walked the
// server component's element tree). The server reads of the TS page (the switch, the invoicer redirect, the profile
// facts, the written rules) are agent's door readRulesPicture. Where a case pins what the page does with the door's
// answer, the door is mocked to answer as the server reads did for the TS rows. Where it pins the reads themselves,
// the case runs against the real door, a stub until agent.api.15 (with agent.api.02's readWrittenRules) lands: those
// are it.fails (needs_stub). The door's owner removes the mark when it lands, wiring each case's row fixtures in as
// the door's apiFetch answers (or into the door's own test), and keeps the scenarios and expected values.

const COMPANY = "aaaaaaaa-0000-4000-8000-000000000001";
const state = vi.hoisted(() => ({
  locale: "sv" as "sv" | "en",
  companyId: null as string | null,
  role: "owner",
  /** False: the door is the real (stub) module; true: it answers with `answer`. */
  mocked: true,
  answer: null as unknown,
}));
const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
vi.mock("@/contexts/CompanyContext", () => ({
  useCompany: () => ({
    company: state.companyId ? { id: state.companyId } : null,
    role: state.role,
  }),
}));
vi.mock("@/components/rules/RulesList", () => ({
  default: () => <div data-part="rules" />,
}));
vi.mock("@/components/rules/BookingBlocks", () => ({
  default: () => <div data-part="blocks" />,
}));
vi.mock("@/components/rules/HandWrittenRules", () => ({
  default: ({ rules }: { rules: readonly ExplicitRule[] }) => (
    <div data-part="own rules" data-rules={JSON.stringify(rules)} />
  ),
}));
const readRulesPicture = vi.hoisted(() => vi.fn());
vi.mock("@/lib/agent-context/rules-picture", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@/lib/agent-context/rules-picture")>();
  readRulesPicture.mockImplementation(async () =>
    state.mocked ? state.answer : actual.readRulesPicture(),
  );
  return { ...actual, readRulesPicture };
});

const { Route } = await import("./index");
const RulesPage = Route.options.component as RouteComponent;

/** The door's answer for a company in the switch. */
function picture(
  settings: {
    vat_registered: boolean;
    moms_period: "monthly" | "quarterly" | "yearly";
    accounting_method: "accrual" | "cash";
  } | null,
  series: string[],
  rules: ExplicitRule[] = [],
): RulesPicture {
  return {
    facts: {
      method: settings?.accounting_method ?? null,
      vatPeriod: settings?.vat_registered ? settings.moms_period : null,
      series,
    },
    rules,
  };
}

/** A mapping_rules row as the profile's read selects it. */
const mappingRule = (
  rule_name: string,
  merchant_pattern: string | null,
  debit_account: string | null,
  vat_treatment: string | null = null,
  description_pattern: string | null = null,
) => ({
  rule_name,
  merchant_pattern,
  description_pattern,
  debit_account,
  vat_treatment,
});

/** The rule a mapping row becomes, as the bookkeeping profile gives an explicit rule. */
const explicit = (
  rule_name: string,
  match: string,
  account_number: string | null,
  vat_treatment: string | null = null,
): ExplicitRule => ({
  rule_name,
  match,
  account_number,
  vat_treatment,
  source: "mapping_rule",
});

const YEARLY = {
  vat_registered: true,
  moms_period: "yearly",
  accounting_method: "accrual",
} as const;

/** The page as its parts: the sentences in it, what follows the top bar, and the rules handed to the section of the company's own. */
async function page() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  // The route component is code-split: the first render suspends on its chunk.
  const { container } = await act(async () =>
    render(
      <IntlProvider
        locale={state.locale}
        messages={state.locale === "en" ? en : sv}
        timeZone="Europe/Stockholm"
      >
        <QueryClientProvider client={queryClient}>
          <Suspense>
            <RulesPage />
          </Suspense>
        </QueryClientProvider>
      </IntlProvider>,
    ),
  );
  if (state.companyId) {
    await waitFor(() => expect(readRulesPicture).toHaveBeenCalled(), {
      timeout: 4000,
    });
    await waitFor(() => expect(queryClient.isFetching()).toBe(0));
  }
  await act(async () => {});
  await waitFor(() => expect(container.querySelector("h1")).not.toBeNull(), {
    timeout: 4000,
  });
  const root = container.querySelector("div.space-y-8");
  const parts = [...(root?.querySelectorAll("p, [data-part]") ?? [])];
  const sentences = parts.filter((el) => el.tagName === "P");
  const own = root?.querySelector('[data-part="own rules"]');
  const shown = {
    sentences: sentences.map((el) => el.textContent),
    sentenceClass: sentences[0]?.className,
    order: parts.map((el) =>
      el.tagName === "P" ? "sentence" : el.getAttribute("data-part"),
    ),
    headings: root?.querySelectorAll("h1, h2, h3, h4, h5, h6").length ?? 0,
    ownRules: own
      ? JSON.parse(own.getAttribute("data-rules") ?? "null")
      : undefined,
    rootChildren: [...(root?.children ?? [])].map((el) =>
      el.getAttribute("data-part"),
    ),
  };
  cleanup();
  return shown;
}

beforeEach(() => {
  vi.clearAllMocks();
  state.locale = "sv";
  state.companyId = COMPANY;
  state.role = "owner";
  state.mocked = true;
  state.answer = null;
});
afterEach(() => {
  cleanup();
});

describe("/rules with the agent picture on", () => {
  it("says how the company books in one quiet sentence above the list, in Swedish", async () => {
    state.answer = picture(YEARLY, ["A"]);
    const shown = await page();
    expect(shown.sentences).toEqual([
      "Företaget bokför med fakturametoden, redovisar moms årsvis och använder serie A.",
    ]);
    expect(shown.order).toEqual(["sentence", "rules", "blocks"]);
    // Plain text in the lowest text tier: no heading, no card, no icon.
    expect(shown.sentenceClass).toBe("text-sm text-muted-foreground");
    expect(shown.headings).toBe(0);
  });

  it("says it in English for an English reader", async () => {
    state.locale = "en";
    state.answer = picture(
      {
        vat_registered: true,
        moms_period: "quarterly",
        accounting_method: "cash",
      },
      ["A", "B"],
    );
    expect((await page()).sentences).toEqual([
      "The company books with the cash method, reports VAT quarterly and uses series A and B.",
    ]);
  });

  it("leaves out a part the company has no value for", async () => {
    // The door gives no VAT period for a company not registered for VAT (agent.api.15's profileFactsFrom).
    state.answer = picture(
      {
        vat_registered: false,
        moms_period: "quarterly",
        accounting_method: "accrual",
      },
      ["A"],
    );
    expect((await page()).sentences).toEqual([
      "Företaget bokför med fakturametoden och använder serie A.",
    ]);
    state.answer = picture(
      {
        vat_registered: true,
        moms_period: "monthly",
        accounting_method: "accrual",
      },
      [],
    );
    expect((await page()).sentences).toEqual([
      "Företaget bokför med fakturametoden och redovisar moms månadsvis.",
    ]);
  });

  it("has no sentence when the company has none of the parts: the page is as without the picture", async () => {
    state.answer = picture(null, []);
    const shown = await page();
    expect(shown.sentences).toEqual([]);
    expect(shown.order).toEqual(["rules", "blocks"]);
  });

  it("has no sentence without an active company, and reads nothing", async () => {
    state.companyId = null;
    state.answer = picture(YEARLY, ["A"]);
    expect((await page()).sentences).toEqual([]);
    expect(readRulesPicture).not.toHaveBeenCalled();
  });

  it.fails("sends the invoicing-only role away before it reads, as the pages with their own reads do (needs_stub agent.api.15)", async () => {
    // The door refuses an invoicer before any read; the stub answers null instead.
    state.mocked = false;
    state.role = "invoicer";
    await page();
    await expect(readRulesPicture.mock.results[0]?.value).rejects.toThrow();
  });

  it.fails("lists the rules the company set itself under the list, each as the bookkeeping profile gives an explicit rule (needs_stub agent.api.02)", async () => {
    // The server's mapping_rules rows: a text that names no one is never applied, and a rule that matches nothing
    // says nothing: neither is listed.
    const rows = [
      mappingRule("Hyra", "FASTIGHETS AB", "5010", "exempt"),
      mappingRule("Bankavgift", null, "6570", null, "MÅNADSAVGIFT"),
      mappingRule("Insättning", "INSÄTTNING", "1930"),
      mappingRule("Tom", null, "6990"),
    ];
    expect(rows).toHaveLength(4);
    state.mocked = false;
    const shown = await page();
    expect(shown.order).toEqual(["sentence", "rules", "own rules", "blocks"]);
    expect(shown.ownRules).toEqual([
      explicit("Hyra", "FASTIGHETS AB", "5010", "exempt"),
      explicit("Bankavgift", "MÅNADSAVGIFT", "6570"),
    ]);
  });

  it.fails("reads them through the caller's own client, for the active company: the active ones, without the rows a booking learned (needs_stub agent.api.02)", async () => {
    // The TS pinned the reads: company_settings, voucher_sequences, then mapping_rules with company_id = the active
    // company, is_active = true and source <> 'auto'. Here the door is the one read, for the active company.
    state.mocked = false;
    const shown = await page();
    expect(readRulesPicture).toHaveBeenCalledTimes(1);
    expect(shown.ownRules).toEqual([explicit("Hyra", "FASTIGHETS AB", "5010")]);
  });

  describe.each([
    ["outside the precedent switch", undefined],
    ["inside the precedent switch", COMPANY],
  ] as const)("the rows a booking learned, %s", (_name, precedent) => {
    /** A mapping_rules row as the table holds it: `source` says who wrote it, a booking ('auto') or a person ('user_description'). */
    const stored = (
      rule_name: string,
      source: "auto" | "user_description",
      priority: number,
      over: Record<string, unknown> = {},
    ) => ({
      company_id: COMPANY,
      is_active: true,
      source,
      priority,
      ...mappingRule(
        rule_name,
        `${rule_name.split(": ")[1].toUpperCase()} AB`,
        "5010",
      ),
      ...over,
    });
    const LEARNED = [
      stored("Learned: Telia", "auto", 8),
      stored("Learned: Ica", "auto", 9),
    ];
    const WRITTEN = [
      stored("Described: Hyresvärden", "user_description", 3),
      stored("Described: Banken", "user_description", 5, {
        debit_account: "6570",
      }),
    ];

    /** The page over the server's rows (BOOKING_PRECEDENT_COMPANY_IDS = precedent): the door reads them. */
    async function pageOver(mappingRules: Record<string, unknown>[]) {
      expect(mappingRules.length).toBeGreaterThan(0);
      expect(precedent === undefined || precedent === COMPANY).toBe(true);
      state.mocked = false;
      return page();
    }
    const names = (rules: unknown) =>
      (rules as Array<{ rule_name: string }>).map((rule) => rule.rule_name);

    it.fails("are no section: a company with only learned rows has the list and the blocks alone (needs_stub agent.api.02)", async () => {
      const shown = await pageOver(LEARNED);
      expect(shown.order).toEqual(["sentence", "rules", "blocks"]);
      expect(shown.ownRules).toBeUndefined();
    });

    it.fails("are left out of the section: a company with both is shown only the rules a person wrote (needs_stub agent.api.02)", async () => {
      const shown = await pageOver([...LEARNED, ...WRITTEN]);
      expect(shown.order).toEqual(["sentence", "rules", "own rules", "blocks"]);
      expect(names(shown.ownRules)).toEqual([
        "Described: Hyresvärden",
        "Described: Banken",
      ]);
      expect(shown.ownRules).toEqual([
        explicit("Described: Hyresvärden", "HYRESVÄRDEN AB", "5010"),
        explicit("Described: Banken", "BANKEN AB", "6570"),
      ]);
    });

    it.fails("leave another company's rules and a rule that is switched off out too (needs_stub agent.api.02)", async () => {
      const shown = await pageOver([
        ...WRITTEN,
        stored("Described: Grannen", "user_description", 1, {
          company_id: "bbbbbbbb-0000-4000-8000-000000000002",
        }),
        stored("Described: Avslutad", "user_description", 2, {
          is_active: false,
        }),
      ]);
      expect(names(shown.ownRules)).toEqual([
        "Described: Hyresvärden",
        "Described: Banken",
      ]);
    });
  });

  it("has no such section for a company with none: the root holds the list and the blocks alone", async () => {
    // The door's rules for mapping_rules [], null, and a rule that names no one: none.
    for (const rules of [[], [], []] as ExplicitRule[][]) {
      state.answer = picture(YEARLY, ["A"], rules);
      const shown = await page();
      expect(shown.order).toEqual(["sentence", "rules", "blocks"]);
      expect(shown.ownRules).toBeUndefined();
    }
  });

  it("has the section without the sentence when the company has rules and none of the sentence's parts", async () => {
    state.answer = picture(
      null,
      [],
      [explicit("Hyra", "FASTIGHETS AB", "5010")],
    );
    expect((await page()).order).toEqual(["rules", "own rules", "blocks"]);
  });

  it.fails("leaves the section out when the rules cannot be read: the rest of the page stands (needs_stub agent.api.02)", async () => {
    // The door logs a failed mapping_rules read ('permission denied') and answers no rules.
    state.mocked = false;
    const shown = await page();
    expect(shown.order).toEqual(["sentence", "rules", "blocks"]);
    expect(shown.sentences).toEqual([
      "Företaget bokför med fakturametoden, redovisar moms årsvis och använder serie A.",
    ]);
  });
});

describe.each([
  ["unset", undefined],
  ["naming another company", "another-company"],
])("/rules with the agent picture %s: as before", (_name, _picture) => {
  // The door answers null for a company outside the switch.
  beforeEach(() => {
    state.answer = null;
  });

  it("is the list and the blocks, with no sentence", async () => {
    const shown = await page();
    expect(shown.sentences).toEqual([]);
    expect(shown.order).toEqual(["rules", "blocks"]);
  });

  it("reads nothing for the sentence or for the company's own rules", async () => {
    await page();
    // The page's one read is the door, which reads nothing for such a company; the page itself fetches nothing.
    expect(readRulesPicture).toHaveBeenCalledTimes(1);
    expect(apiFetch).not.toHaveBeenCalled();
  });

  it("has no section of the company's own rules, whatever rules it has", async () => {
    const shown = await page();
    expect(shown.order).toEqual(["rules", "blocks"]);
    expect(shown.ownRules).toBeUndefined();
  });

  it("keeps the list and the blocks as the two children of the page root", async () => {
    expect((await page()).rootChildren).toEqual(["rules", "blocks"]);
  });
});
