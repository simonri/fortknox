/*
 * Ports of Accounted's src/app/(public)/privacy/__tests__/collections-delivery-disclosures.test.ts and
 * collections-recipient-named.test.ts (workspace.web.01). The first suite's personnummer case is in
 * services/api/src/api/tests/workspace/test_legal_disclosures.py, against the database's own CHECK.
 */
import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";
import { RECIPIENTS } from "@/lib/legal/subprocessors";
import {
  DPA_FILE,
  flat,
  PRIVACY_FILE,
  REPO_ROOT,
  WEB_SRC,
} from "./-legal-sources";

const PRIVACY = flat(fs.readFileSync(PRIVACY_FILE, "utf8"));
const DPA = flat(fs.readFileSync(DPA_FILE, "utf8"));

/**
 * The provider-neutral disclosure of invoice delivery and collection through an inkasso- och utskicksföretag that the
 * customer activates itself: a recipient category, the data that reaches it and when, and the role split. The customer
 * contracts with the provider directly, so it is not one of our underbiträden and never a row in the recipient list.
 */
describe("invoice delivery and collection recipients (provider-neutral)", () => {
  it("the DPA lists the purpose and the personnummer category for private customers", () => {
    expect(DPA).toContain(
      "lämna fakturor till påminnelse och inkasso, och skicka fakturor, via ett inkasso- och utskicksföretag som Kunden själv aktiverar",
    );
    expect(DPA).toContain("för privatpersoner även personnummer");
  });

  it("both pages describe the provider as a recipient the customer engages, not our underbiträde", () => {
    expect(DPA).toContain("Inkasso- och utskicksföretag som Kunden aktiverar.");
    expect(DPA).toContain(
      "Företaget anlitas inte av Biträdet och är inte Biträdets underbiträde",
    );
    expect(PRIVACY).toContain("Inkasso- och utskicksföretag som du aktiverar.");
    expect(PRIVACY).toContain(
      "Företaget är en mottagare som du själv anlitar, inte vårt underbiträde",
    );
  });

  it("never adds the activated provider to the recipient list", () => {
    // A row there would make it our underbiträde (or our own processor), with
    // the 30-day notice in /dpa point 6. The provider is disclosed in prose.
    const list = JSON.stringify(RECIPIENTS).toLowerCase();
    expect(list).not.toContain("inkasso");
    expect(list).not.toContain("utskick");
  });

  it("ties every transfer to an instruction and nothing to the time before the application", () => {
    // Data leaves at "Skicka ansökan", before the provider approves; "Aktiverat"
    // in the app means approved, so the pages name the user's own steps instead.
    expect(DPA).toContain("utgör dokumenterade instruktioner enligt punkt 2");
    expect(DPA).toContain(
      "Inga uppgifter lämnas till företaget innan Kunden har godkänt företagets villkor och skickat in ansökan om aktivering.",
    );
    expect(PRIVACY).toContain(
      "Inget skickas innan en ägare eller administratör har godkänt företagets villkor och skickat in ansökan, och sedan bara följande:",
    );
  });

  it("lists every customer field and case input the transfers carry, on both pages", () => {
    // The lists are exhaustive ("bara följande"), so they must cover the whole
    // debtor block a handover or delivery sends (contact details included), the
    // payments and credits sent with a handover, case actions with their
    // message, and reverts sent after a case has closed.
    for (const page of [DPA, PRIVACY]) {
      expect(page).toContain(
        "namn, postadress, e-post och telefonnummer när de finns, samt organisationsnummer eller, för privatpersoner, personnummer",
      );
      expect(page).toContain(
        "fakturan med de betalningar och krediteringar som redan finns på den",
      );
      expect(page).toContain(
        "till exempel paus, återkallelse eller bestridande, med eventuellt meddelande från",
      );
      expect(page).toContain(
        "Om en rapporterad betalning senare tas bort eller ändras meddelas det också, även efter att ärendet har avslutats.",
      );
      expect(page).toContain("namnet på den som godkänner villkoren");
      expect(page).toContain(
        "firmatecknarens e-post om signeringslänken ska skickas dit",
      );
    }
  });
});

/** A Swedish aktiebolag named with its organisationsnummer: "Name AB (org.nr NNNNNN-NNNN)". */
const NAMED_RECIPIENT =
  /([A-ZÅÄÖ][\p{L}-]*(?: [A-ZÅÄÖ][\p{L}-]*)* AB) \(org\.nr (\d{6}-\d{4})\)/gu;

function namedRecipients(
  page: string,
): Array<{ name: string; orgNumber: string }> {
  const seen = new Map<string, { name: string; orgNumber: string }>();
  for (const match of page.matchAll(NAMED_RECIPIENT)) {
    seen.set(`${match[1]}|${match[2]}`, {
      name: match[1],
      orgNumber: match[2],
    });
  }
  return [...seen.values()];
}

/** Swedish organisationsnummer check digit (Luhn over the first nine digits). */
function hasValidCheckDigit(orgNumber: string): boolean {
  const digits = orgNumber.replace("-", "");
  let sum = 0;
  for (let i = 0; i < 9; i++) {
    const product = Number(digits[i]) * (i % 2 === 0 ? 2 : 1);
    sum += Math.floor(product / 10) + (product % 10);
  }
  return (10 - (sum % 10)) % 10 === Number(digits[9]);
}

function escapeRegExp(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

/** Every index at which `needle` occurs in `haystack`. */
function indexesOf(haystack: string, needle: string): number[] {
  const found: number[] = [];
  for (
    let at = haystack.indexOf(needle);
    at !== -1;
    at = haystack.indexOf(needle, at + 1)
  ) {
    found.push(at);
  }
  return found;
}

function section(
  page: string,
  from: string,
  to: string,
): { start: number; end: number } {
  const start = page.indexOf(from);
  const end = page.indexOf(to, start);
  expect(start, `section "${from}" not found`).toBeGreaterThan(-1);
  expect(end, `section "${to}" not found after "${from}"`).toBeGreaterThan(
    start,
  );
  return { start, end };
}

const [RECIPIENT] = namedRecipients(DPA);

/**
 * The company a customer can activate for reminders and collection. The name is read from the pages instead of repeated
 * here, so the two pages stay the only files that name it.
 */
describe("named collections recipient on /dpa and /privacy", () => {
  it("both pages name the same single company with a valid organisationsnummer", () => {
    expect(namedRecipients(DPA)).toHaveLength(1);
    expect(namedRecipients(PRIVACY)).toEqual([RECIPIENT]);
    expect(hasValidCheckDigit(RECIPIENT.orgNumber)).toBe(true);
  });

  it("names it for reminders and collection only, with its role taken from its own privacy policy", () => {
    // Invoice delivery through the provider is not offered: the pages name the
    // company only for påminnelser och inkasso. A delivery channel that goes
    // live later has to update both pages before it is switched on.
    const named = escapeRegExp(
      `${RECIPIENT.name} (org.nr ${RECIPIENT.orgNumber})`,
    );
    const role = `enligt bolagets integritetspolicy är ${RECIPIENT.name} personuppgiftsansvarig för den behandling bolaget utför i sin inkassoverksamhet.`;
    for (const page of [DPA, PRIVACY]) {
      expect(page).toMatch(
        new RegExp(`${named},? för påminnelser och inkasso;`),
      );
      expect(page).toContain(role);
    }
  });

  it("names it only in the recipient prose, never as a sub-processor", () => {
    const dpaSection = section(DPA, "6. Underbiträden", "7. Säkerhet");
    for (const at of indexesOf(DPA, RECIPIENT.name)) {
      expect(at).toBeGreaterThan(dpaSection.start);
      expect(at).toBeLessThan(dpaSection.end);
    }

    // On /privacy: inside section 10, below the recipient table. A row in
    // lib/legal/subprocessors.ts would make the company our underbiträde, with
    // the 30-day notice in /dpa point 6.
    const privacySection = section(PRIVACY, "10. Mottagare", "11. Överföring");
    const tableEnd = PRIVACY.indexOf(
      '<RecipientTable view="privacy" />',
      privacySection.start,
    );
    expect(tableEnd).toBeGreaterThan(privacySection.start);
    const occurrences = indexesOf(PRIVACY, RECIPIENT.name);
    expect(occurrences.length).toBeGreaterThan(0);
    for (const at of occurrences) {
      expect(at).toBeGreaterThan(tableEnd);
      expect(at).toBeLessThan(privacySection.end);
    }
  });

  it("no other app source file names it", () => {
    // The company name without " AB", lower-cased: catches inflected,
    // compound and camelCase forms and host names.
    const stem = RECIPIENT.name.replace(/ AB$/, "").toLowerCase();
    expect(stem.length).toBeGreaterThanOrEqual(4);

    const TEXT_FILE =
      /\.(ts|tsx|js|mjs|cjs|py|json|md|mdx|css|sql|txt|ya?ml|html)$/;
    const naming: string[] = [];
    const walk = (dir: string): void => {
      for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
        if (entry.name === "node_modules" || entry.name.startsWith("."))
          continue;
        const full = path.join(dir, entry.name);
        if (entry.isDirectory()) walk(full);
        else if (
          TEXT_FILE.test(entry.name) &&
          fs.readFileSync(full, "utf8").toLowerCase().includes(stem)
        )
          naming.push(full);
      }
    };
    walk(WEB_SRC);
    walk(path.join(REPO_ROOT, "services/api/src/api"));

    expect(naming.sort()).toEqual([DPA_FILE, PRIVACY_FILE].sort());
  }, 30_000);
});
