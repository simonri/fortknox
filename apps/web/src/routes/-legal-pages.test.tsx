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
