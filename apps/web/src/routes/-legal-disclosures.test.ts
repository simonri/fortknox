/*
 * Port of Accounted's src/app/(public)/privacy/__tests__/ai-and-replay-disclosures.test.ts (workspace.web.01): the
 * cases about the pages' wording, the recipient list and the web app. The ones that hold the wording to the API's code
 * are in services/api/src/api/tests/workspace/test_legal_disclosures.py, where that code can be run.
 *
 * What reads /terms, /subprocessors or the acceptance prompt waits, skipped, for workspace.web.02 (-source-pins.ts).
 */
import { describe, expect, it } from "vitest";
import { LEGAL_DOCUMENTS, LEGAL_PATHS } from "@/lib/legal/documents";
import { RECIPIENTS, recipientsFor } from "@/lib/legal/subprocessors";
import { ownerAtPin } from "./_app/-source-pins";
import { code, flat, read, readRepo } from "./-legal-sources";

const PRIVACY = read("routes/privacy.tsx");
const DPA = read("routes/dpa.tsx");
const CLIENT = read("lib/analytics/client.ts");
const otherPagesIt = it.skipIf(!ownerAtPin("workspace.web.02"));

function recipient(namePart: string) {
  const row = RECIPIENTS.find((r) => r.name.includes(namePart));
  expect(row, `no ${namePart} row in lib/legal/subprocessors.ts`).toBeTruthy();
  return row!;
}

describe("AI provider disclosures", () => {
  it("never mentions OpenAI on a legal page or in the recipient list", () => {
    // A published artifact once listed OpenAI as a processor; no code path
    // calls OpenAI, so any mention is factually wrong.
    for (const src of [PRIVACY, DPA, JSON.stringify(RECIPIENTS)]) {
      expect(src.toLowerCase()).not.toContain("openai");
    }
  });

  otherPagesIt("nor on /terms or /subprocessors", () => {
    for (const page of ["routes/terms.tsx", "routes/subprocessors.tsx"]) {
      expect(read(page).toLowerCase()).not.toContain("openai");
    }
  });

  it("describes the AI row without a sub-processor verdict on the model's maker", () => {
    // Whether Anthropic is an underbiträde of AWS is a contractual question
    // between AWS and Anthropic that this repo cannot verify, so the row must
    // not assert it either way.
    const aws = recipient("Amazon Bedrock");
    expect(aws.purpose).toContain("AI-anropen skickas till Amazon Bedrock");
    expect(aws.purpose).toContain(
      "modellerna som används är Anthropics Claude-modeller, körda inom Bedrock",
    );
    expect(JSON.stringify(aws)).not.toContain("underbiträde");
  });

  it("keeps one recipient list: the DPA and privacy pages render it, never their own", () => {
    expect(DPA).toContain('href="/subprocessors"');
    expect(PRIVACY).toContain('href="/subprocessors"');
    expect(PRIVACY).toContain('<RecipientTable view="privacy" />');
    // A vendor named in a page's own prose next to the shared table is how
    // the lists diverged before; the DPA names none.
    expect(DPA).not.toContain("Anthropic");
    expect(DPA).not.toContain("Supabase");
  });

  otherPagesIt("/subprocessors renders the same list", () => {
    expect(read("routes/subprocessors.tsx")).toContain(
      '<RecipientTable view="dpa" />',
    );
  });

  it("splits the list by role without dropping anyone", () => {
    const dpa = recipientsFor("dpa").map((r) => r.name);
    const privacy = recipientsFor("privacy").map((r) => r.name);
    for (const r of RECIPIENTS) {
      expect(dpa.includes(r.name) || privacy.includes(r.name), r.name).toBe(
        true,
      );
    }
    // Hosting carries both the customer's books and our own account data.
    expect(dpa.some((n) => n.startsWith("Supabase"))).toBe(true);
    expect(privacy.some((n) => n.startsWith("Supabase"))).toBe(true);
  });

  it("names nobody who only billed the subscription (RULINGS 17)", () => {
    for (const src of [PRIVACY, JSON.stringify(RECIPIENTS)]) {
      expect(src).not.toMatch(/Stripe|abonnemang/i);
    }
  });
});

describe("session replay disclosure matches the masking config", () => {
  it("is actually deny-by-default in the PostHog init", () => {
    const client = code(CLIENT);
    expect(client).toContain("maskAllInputs: true");
    expect(client).toContain('maskTextSelector: "*"');
    expect(client).toContain("maskTextFn: replayMaskText");
    // No maskInputFn: rrweb masks every input value with no exceptions. If one
    // is ever added, the "utan undantag" wording below becomes a lie.
    expect(client).not.toContain("maskInputFn");
  });

  it("states the deny-by-default guarantee, not just a masking feature", () => {
    const page = flat(PRIVACY);
    expect(page).toContain("maskering standardläget");
    expect(page).toContain("kan inte stängas av");
    expect(page).toContain("maskeras utan undantag");
    // The failure mode for untagged new UI is over-masking, never leakage
    // (lib/analytics/replay-masking.ts).
    expect(page).toContain("övermaskering");
  });
});

describe("sign-in and access disclosures match the code", () => {
  it("describes the sign-in the product has, never a magic link", () => {
    for (const src of [PRIVACY, DPA]) {
      expect(src.toLowerCase()).not.toContain("magic link");
    }
    expect(flat(DPA)).toContain("TOTP");
  });

  otherPagesIt("nor does /subprocessors", () => {
    expect(read("routes/subprocessors.tsx").toLowerCase()).not.toContain(
      "magic link",
    );
  });

  it("serves every legal page without a session", () => {
    // Accounted's middleware is the API's session gate (api.auth.proxy).
    const gate = readRepo("services/api/src/api/auth/proxy.py");
    expect(gate).toContain("if pathname in LEGAL_PATHS:\n    return response");
    // The API's documents (api.workspace.legal_documents) are the web's: a path
    // the API does not know would ask for a session.
    const documents = readRepo(
      "services/api/src/api/workspace/legal_documents.py",
    );
    for (const d of Object.values(LEGAL_DOCUMENTS)) {
      const accepted = d.acceptanceVersion
        ? `"${d.acceptanceVersion}"`
        : "None";
      const previous = d.previousVersionPaths
        ? `, (${d.previousVersionPaths.map((path) => `"${path}",`).join(" ")})`
        : "";
      expect(documents).toContain(
        `LegalDocument("${d.key}", "${d.path}", "${d.updatedAt}", ${accepted}${previous})`,
      );
    }
    expect([...LEGAL_PATHS].sort()).toEqual(
      Object.values(LEGAL_DOCUMENTS)
        .flatMap((d) => [d.path, ...(d.previousVersionPaths ?? [])])
        .sort(),
    );
    // Customers who signed up before terms v2 are bound by the earlier
    // wording, so it stays reachable without a login.
    expect(LEGAL_PATHS).toContain("/terms/2026-10-22");
  });
});

describe("consent matches the code", () => {
  it("starts PostHog only from AnalyticsIdentify, on unless the person switched it off", () => {
    // Product decision 2026-10-22: on by default, opt-out in settings. The
    // page must say opt-out and legitimate interest, never consent.
    const instrumentation = code(
      read("lib/analytics/instrumentation-client.ts"),
    );
    expect(instrumentation).not.toContain("posthog.init");
    expect(instrumentation).not.toMatch(/from ["']posthog-js["']/);
    expect(code(read("components/AnalyticsIdentify.tsx"))).toContain(
      "analyticsOn: analyticsConsent",
    );
    const order = code(read("lib/analytics/identify.ts"));
    expect(order).toContain("if (!input.analyticsOn) return false");
    expect(order).toContain("initAnalytics()");
    expect(flat(code(read("components/shell/DashboardShell.tsx")))).toContain(
      "analyticsConsent={ context.acceptance.analyticsConsent !== false }",
    );
    const page = flat(PRIVACY);
    expect(page).toContain(
      "påslagna när du är inloggad, och du kan när som helst stänga av dem",
    );
    expect(page).not.toContain("startar först när du har godkänt dem");
  });

  otherPagesIt(
    "claims recorded acceptances only while the acceptance prompt is on",
    () => {
      const gate = code(read("components/legal/LegalAcceptanceGate.tsx"));
      expect(gate).toMatch(/PROMPT_ENABLED = (true|false)/);
      expect(
        flat(DPA).includes(
          "Tjänsten sparar vem som godkände vilken version och när",
        ),
      ).toBe(gate.includes("PROMPT_ENABLED = true"));
    },
  );
});
