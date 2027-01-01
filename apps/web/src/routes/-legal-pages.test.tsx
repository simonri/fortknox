// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import { type ComponentType, Suspense } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  ACCEPTED_DOCUMENTS,
  LEGAL_DOCUMENTS,
  LEGAL_PATHS,
} from "@/lib/legal/documents";
import { recipientsFor } from "@/lib/legal/subprocessors";
import sv from "@/messages/sv.json";
import { Route as DpaRoute } from "@/routes/dpa";
import { Route as PrivacyRoute } from "@/routes/privacy";
import { Route as SubprocessorsRoute } from "@/routes/subprocessors";
import { Route as TermsRoute } from "@/routes/terms";
import { Route as PreviousTermsRoute } from "@/routes/terms_.2026-10-22";
import { read } from "./-legal-sources";

vi.mock("@tanstack/react-router", async (original) => ({
  ...(await original<typeof import("@tanstack/react-router")>()),
  useRouter: () => ({ history: { push: vi.fn() } }),
}));

async function renderPage(component: unknown): Promise<HTMLElement> {
  const Page = component as ComponentType & {
    preload?: () => Promise<unknown>;
  };
  await Page.preload?.();
  return render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <Suspense>
        <Page />
      </Suspense>
    </IntlProvider>,
  ).container;
}

afterEach(cleanup);

/** workspace.web.01 (no Accounted test renders the pages): each public document names Fortknox and its own date. */
describe("/dpa", () => {
  it("renders the agreement with its version, date and links to its sibling documents", async () => {
    const container = await renderPage(DpaRoute.options.component);
    expect(
      await screen.findByRole("heading", {
        level: 1,
        name: "Personuppgiftsbiträdesavtal",
      }),
    ).toBeTruthy();
    const text = container.textContent ?? "";
    expect(text).toContain(`Version ${LEGAL_DOCUMENTS.dpa.acceptanceVersion}`);
    expect(text).toContain(
      `Senast uppdaterad: ${LEGAL_DOCUMENTS.dpa.updatedAt}`,
    );
    for (let point = 1; point <= 14; point += 1) {
      expect(text).toContain(`${point}. `);
    }
    expect(text).toContain("Bilaga B: Tekniska och organisatoriska åtgärder");
    expect(text).not.toMatch(/Accounted|Arcim|undefined/);
    const hrefs = [...container.querySelectorAll("a")].map((a) =>
      a.getAttribute("href"),
    );
    expect(hrefs).toContain("/terms");
    expect(hrefs).toContain("/subprocessors");
  });

  it("keeps the document list the session gate and the acceptance flow read", () => {
    expect(LEGAL_PATHS).toEqual([
      "/terms",
      "/terms/2026-10-22",
      "/privacy",
      "/dpa",
      "/subprocessors",
    ]);
    expect(ACCEPTED_DOCUMENTS).toEqual(["terms", "dpa"]);
  });
});

describe("/privacy", () => {
  it("renders the policy with its date, every point and the recipient list", async () => {
    const container = await renderPage(PrivacyRoute.options.component);
    expect(
      await screen.findByRole("heading", {
        level: 1,
        name: "Integritetspolicy",
      }),
    ).toBeTruthy();
    const text = container.textContent ?? "";
    expect(text).toContain(
      `Senast uppdaterad: ${LEGAL_DOCUMENTS.privacy.updatedAt}`,
    );
    for (let point = 1; point <= 14; point += 1) {
      expect(text).toContain(`${point}. `);
    }
    expect(text).not.toMatch(/Accounted|Arcim|undefined/);
    // The privacy view of the list: whom we use for our own data, not who only sees the customer's books.
    const recipients = recipientsFor("privacy");
    expect(recipients.length).toBeGreaterThan(0);
    for (const recipient of recipients) {
      const row = screen.getByRole("cell", { name: recipient.name });
      expect(row.parentElement?.textContent).toContain(recipient.safeguard);
    }
    expect(screen.queryByRole("cell", { name: /Enable Banking/ })).toBeNull();
    const hrefs = [...container.querySelectorAll("a")].map((a) =>
      a.getAttribute("href"),
    );
    expect(hrefs).toContain("/dpa");
    expect(hrefs).toContain("/subprocessors");
  });
});

const headings = (container: HTMLElement) =>
  [...container.querySelectorAll("h1, h2, h3, [data-slot=card-title]")].map(
    (heading) => heading.textContent ?? "",
  );
const hrefsOf = (container: HTMLElement) =>
  [...container.querySelectorAll("a")].map((a) => a.getAttribute("href"));

/** The document's numbered points ("5.6"), as each paragraph opens. */
function pointsOf(container: HTMLElement): string[] {
  return [...container.querySelectorAll("p")].flatMap(
    (p) => p.textContent?.trim().match(/^(\d+\.\d+)[. ]/)?.[1] ?? [],
  );
}

/** Points left out with the subscription (RULINGS 17) leave no hole, and no reference to a point that is gone. */
function expectNumberedWithoutHoles(container: HTMLElement, sections: number) {
  const text = container.textContent ?? "";
  for (let n = 1; n <= sections; n += 1) expect(text).toContain(`${n}. `);
  expect(text).not.toContain(`${sections + 1}. `);
  const points = pointsOf(container);
  const last = new Map<number, number>();
  for (const point of points) {
    const [section, item] = point.split(".").map(Number) as [number, number];
    expect(item, point).toBe((last.get(section) ?? 0) + 1);
    last.set(section, item);
  }
  const referred = [
    ...text.matchAll(/(?:enligt|perioden i|Avsnitten) (\d+\.\d+)/g),
  ].map((m) => m[1]);
  for (const point of referred) expect(points).toContain(point);
}

describe("/terms", () => {
  it("renders the terms with their version and the wording they replace", async () => {
    const container = await renderPage(TermsRoute.options.component);
    expect(
      await screen.findByRole("heading", { level: 1, name: "Användarvillkor" }),
    ).toBeTruthy();
    const text = container.textContent ?? "";
    expect(text).toContain(
      `Version ${LEGAL_DOCUMENTS.terms.acceptanceVersion}`,
    );
    expect(text).toContain(
      `Senast uppdaterad: ${LEGAL_DOCUMENTS.terms.updatedAt}`,
    );
    expect(text).toContain("bokföringstjänsten Fortknox");
    expect(text).not.toMatch(/Accounted|Arcim|undefined/i);
    expectNumberedWithoutHoles(container, 16);
    expect(headings(container).join()).not.toContain("Priser");
    expect(text).toContain("Vid upphörande gäller avsnitt 8.");
    expect(text).toContain("8. Kunddata, export och lagring efter upphörande");
    const hrefs = hrefsOf(container);
    for (const path of ["/dpa", "/privacy", "/subprocessors"]) {
      expect(hrefs).toContain(path);
    }
    expect(hrefs).toContain(LEGAL_DOCUMENTS.terms.previousVersionPaths?.[0]);
  });
});

describe("/terms/2026-10-22", () => {
  it("keeps the earlier wording at its own address, not inside /terms", async () => {
    // terms_.: its own page at the path, where terms/ would nest it in /terms.
    expect(read("routeTree.gen.ts")).toContain(
      `'${LEGAL_DOCUMENTS.terms.previousVersionPaths?.[0]}': typeof`,
    );
    const container = await renderPage(PreviousTermsRoute.options.component);
    expect(
      await screen.findByRole("heading", {
        level: 1,
        name: "Användarvillkor, tidigare version",
      }),
    ).toBeTruthy();
    const text = container.textContent ?? "";
    expect(text).toContain(
      `Gäller för kunder som registrerade sig före ${LEGAL_DOCUMENTS.terms.acceptanceVersion}`,
    );
    expect(text).toContain("Senast uppdaterad: 2026-10-22");
    expect(text).not.toMatch(/Accounted|Arcim|undefined/i);
    expectNumberedWithoutHoles(container, 14);
    expect(text).toContain("bestämmelserna i avsnitt 7");
    expect(text).toContain("7. Datalagring, arkivering och portabilitet");
  });
});

describe("/subprocessors", () => {
  it("lists who handles the customer's books, and only them", async () => {
    const container = await renderPage(SubprocessorsRoute.options.component);
    expect(
      await screen.findByRole("heading", { level: 1, name: "Underbiträden" }),
    ).toBeTruthy();
    const text = container.textContent ?? "";
    expect(text).toContain(
      `Senast uppdaterad: ${LEGAL_DOCUMENTS.subprocessors.updatedAt}`,
    );
    expect(text).not.toMatch(/Accounted|Arcim|undefined/i);
    const names = recipientsFor("dpa").map((r) => r.name);
    expect(names.length).toBeGreaterThan(0);
    for (const name of names) {
      expect(screen.getByRole("cell", { name })).toBeTruthy();
    }
    for (const other of recipientsFor("privacy")) {
      if (!names.includes(other.name)) {
        expect(screen.queryByRole("cell", { name: other.name })).toBeNull();
      }
    }
    expect(hrefsOf(container)).toContain("/dpa");
    expect(hrefsOf(container)).toContain("/privacy");
  });
});
