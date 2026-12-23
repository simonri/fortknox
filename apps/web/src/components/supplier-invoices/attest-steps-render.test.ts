/**
 * Port of Accounted's src/components/supplier-invoices/__tests__/attest-steps-render.test.ts: the invoice page's attest
 * panel, ported early by purchasing.delta.01 with the panel. purchasing.web.05 adds the attest mail's list page and
 * single-invoice page (AttestBatchPage, AttestLinkPage) to both cases when it ports them. looksSwedish is a private
 * copy of Accounted's scripts/checks/swedish-ui-literal.mjs check, as in agent-memory-panel-language.test.ts.
 *
 * The step an invoice is at and a substitute, as the attest panel shows them (#192): rendered under both catalogues,
 * so a missing key or a broken ICU argument fails here, and English shows no Swedish.
 */
import { createElement } from "react";
import { describe, expect, it, vi } from "vitest";
import { renderInLocale, visibleText } from "@/tests/i18n-render";
import {
  SupplierInvoiceAttestPanel,
  type SupplierInvoiceAttestState,
} from "./SupplierInvoiceAttestPanel";

vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: () => {} }),
}));

const SWEDISH_LETTERS = /[åäöÅÄÖ]/;
const SWEDISH_FUNCTION_WORDS =
  /(?:^|[^\p{L}\p{N}_])(?:och|eller|inte|ej|alla|att|som|ska|ingen|inga|konto|konton|sida|sidan|visar|av|kunde|finns|spara|avbryt)(?=$|[^\p{L}\p{N}_])/iu;
const CODE_TOKEN = /^\S*[./:_#@=\\]\S*$/;

/** True when `text` reads as Swedish prose rather than code or English (swedish-ui-literal.mjs looksSwedish). */
function looksSwedish(text: string): boolean {
  const trimmed = text.trim();
  if (!/\p{L}{2}/u.test(trimmed) || CODE_TOKEN.test(trimmed)) return false;
  return SWEDISH_LETTERS.test(trimmed) || SWEDISH_FUNCTION_WORDS.test(trimmed);
}

const petra = { user_id: "petra", name: "Petra Projekt", email: null };
const pal = { user_id: "pal", name: "Pål Platschef", email: null };
const bosse = { user_id: "bosse", name: "Bosse Backup", email: null };

const state: SupplierInvoiceAttestState = {
  supplier_invoice_id: "inv-1",
  policy: {
    enabled: true,
    mode: "any",
    threshold_amount: null,
    preparer_may_attest: false,
    two_step_from_sek: null,
  },
  required: true,
  satisfied: false,
  blocked: false,
  approved_at: null,
  approved_by: null,
  approved: [],
  remaining: [
    { ...pal, limit_sek: null, stands_in_for: null },
    { ...bosse, limit_sek: null, stands_in_for: pal },
  ],
  amount_sek: 30000,
  steps: 1,
  approvals_needed: 2,
  needs_covering: false,
  stage: "pre",
  pre_attest: [
    {
      project: "P100",
      project_name: "Kv. Eken",
      done: true,
      approved_by: petra,
      attesters: [],
    },
    {
      project: "P200",
      project_name: "Kv. Linden",
      done: false,
      approved_by: null,
      attesters: [pal],
    },
  ],
  acts_for: pal,
  latest_rejection: null,
  attestations: [
    {
      attestation_id: "a-1",
      user: bosse,
      decision: "approved",
      comment: null,
      source: "email_link",
      decided_at: "2026-11-07T09:00:00Z",
      step: 1,
      stage: "pre",
      on_behalf_of: petra,
    },
  ],
  viewer: {
    may_approve: true,
    may_reject: true,
    reason: null,
    acts_for: "pal",
  },
};

const panelIn = (
  locale: "sv" | "en",
  shown: SupplierInvoiceAttestState = state,
) =>
  visibleText(
    renderInLocale(
      createElement(SupplierInvoiceAttestPanel, {
        state: shown,
        onChanged: () => {},
      }),
      locale,
    ),
  );

describe("the attest step and substitutes on the pages", () => {
  it("names the step, each project's förattest and the substitute in Swedish", () => {
    const panel = panelIn("sv").join(" | ");
    expect(panel).toContain("Steg 1 av 2: förattest");
    expect(panel).toContain(
      "Förattest för P100 Kv. Eken: godkänd av Petra Projekt",
    );
    expect(panel).toContain(
      "Förattest för P200 Kv. Linden: väntar på en av Pål Platschef",
    );
    expect(panel).toContain("Du attesterar i stället för Pål Platschef.");
    expect(panel).toContain("Bosse Backup för Petra Projekt godkände");
  });

  it("shows no Swedish in English", () => {
    const swedish = panelIn("en").filter(
      (text) =>
        looksSwedish(text) &&
        !/Kv\.|Byggvaror|Bygg AB|Projekt|Platschef|Ekonomi/.test(text),
    );
    expect(swedish).toEqual([]);
    expect(panelIn("en").join(" | ")).toContain("Step 1 of 2: pre-approval");
  });

  it("renders nothing when no policy governs the invoice and no decision exists", () => {
    expect(
      panelIn("sv", { ...state, required: false, attestations: [] }),
    ).toEqual([]);
  });
});
