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
import sv from "@/messages/sv.json";
import { Route as DpaRoute } from "@/routes/dpa";

vi.mock("@tanstack/react-router", async (original) => ({
  ...(await original<typeof import("@tanstack/react-router")>()),
  useRouter: () => ({ history: { push: vi.fn() } }),
}));

/** workspace.web.01 (no Accounted test renders the page): the public DPA names Fortknox and its own version. */
describe("/dpa", () => {
  afterEach(cleanup);

  it("renders the agreement with its version, date and links to its sibling documents", async () => {
    const Page = DpaRoute.options.component as ComponentType & {
      preload?: () => Promise<unknown>;
    };
    await Page.preload?.();
    const { container } = render(
      <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
        <Suspense>
          <Page />
        </Suspense>
      </IntlProvider>,
    );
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
