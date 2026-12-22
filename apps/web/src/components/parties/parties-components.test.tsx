// @vitest-environment jsdom
/**
 * parties.delta.02 (Accounted has no component test for these): what the f55bc8614 pin gave the marks, the facts
 * section, the dossier drawer and the customer form, against the API mocked at apiFetch.
 */
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { ComponentProps, ReactElement } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import CustomerForm from "@/components/customers/CustomerForm";
import type { Dossier } from "@/lib/parties/register";
import type { SuggestionReason } from "@/lib/parties/suggest";
import sv from "@/messages/sv.json";
import { BrandMark, GlyphMark } from "./BrandMark";
import { reasonText } from "./format";
import { PartyDossier } from "./PartyDossier";
import { PartyFactsSection } from "./PartyFactsSection";

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
vi.mock("@/lib/hooks/use-can-write", () => ({
  useCanWrite: () => ({ canWrite: true }),
}));

const show = (ui: ReactElement) =>
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      {ui}
    </IntlProvider>,
  );
const requests = () => apiFetch.mock.calls.map(([path]) => path as string);

beforeEach(() => {
  apiFetch.mockReset();
  apiFetch.mockImplementation(async () => new Response("{}", { status: 404 }));
});
afterEach(cleanup);

describe("BrandMark", () => {
  it("keeps the tinted initials by default, for a known vendor too", () => {
    const { container } = show(<BrandMark name="Google Ireland Limited" />);
    expect(container.querySelector("svg")).toBeNull();
    expect(container.textContent).toBe("GI");
  });

  it("draws a known vendor's own mark, and falls back to the initials", () => {
    const { container } = show(
      <BrandMark name="Google Ireland Limited" variant="mark" />,
    );
    expect(container.querySelector("svg path")).not.toBeNull();
    cleanup();
    const unknown = show(<BrandMark name="Rörmokarn Ek" variant="mark" />);
    expect(unknown.container.querySelector("svg")).toBeNull();
    expect(unknown.container.textContent).toBe("RE");
  });

  it("shows the stored icon of a vendor without a mark, until it fails to load", () => {
    const { container } = show(
      <BrandMark
        name="Rörmokarn Ek"
        variant="mark"
        logoUrl="https://bucket.test/icon.png"
      />,
    );
    const icon = container.querySelector("img") as HTMLImageElement;
    expect(icon.src).toBe("https://bucket.test/icon.png");
    fireEvent.error(icon);
    expect(container.querySelector("img")).toBeNull();
    expect(container.textContent).toBe("RE");
  });

  it("puts a door's glyph on the quiet chip", () => {
    const { container } = show(<GlyphMark size={40}>x</GlyphMark>);
    expect((container.firstChild as HTMLElement).style.width).toBe("40px");
    expect(container.textContent).toBe("x");
  });
});

const dossier = (orgNumber: string | null): Dossier => ({
  party: {
    id: "p1",
    displayName: "Kontorsvaror AB",
    legalName: null,
    orgNumber,
    vatNumber: null,
    aliasKeys: [],
    roles: { customerId: null, supplierId: "s1" },
    defaultRoles: [],
    status: "confirmed",
  } as unknown as Dossier["party"],
  facts: [],
  identities: [],
  decisions: [],
  vouchers: [],
  similar: [],
});

describe("reasonText", () => {
  const t = (key: string, values?: Record<string, string | number>) =>
    `${key}(${Object.values(values ?? {}).join(",")})`;
  const reason = { occurrences: 12, docs: 3 } as SuggestionReason;

  it("writes a twelve-digit org number in its ten-digit form", () => {
    expect(
      reasonText(t, { ...reason, org_number: "165560160680" }, null),
    ).toContain("reason_org(556016-0680,3)");
    expect(reasonText(t, reason, null, "165560160680")).toContain(
      "reason_org_picked(556016-0680)",
    );
  });
});

describe("PartyFactsSection with nothing from the register", () => {
  const facts = (
    props: Partial<ComponentProps<typeof PartyFactsSection>> = {},
  ) =>
    show(
      <PartyFactsSection
        partyId="p1"
        rowName="Kontorsvaror AB"
        canWrite
        dossier={dossier("5566778899")}
        registry={null}
        scbEnabled
        onChanged={vi.fn()}
        {...props}
      />,
    );

  it("is one quiet line that fetches by the org number", () => {
    facts();
    expect(screen.queryByText(sv.parties.facts_section_title)).toBeNull();
    fireEvent.click(
      screen.getByRole("button", { name: sv.parties.facts_empty_fetch }),
    );
    expect(apiFetch).toHaveBeenCalledTimes(1);
  });

  it("fetches by a number stored in its twelve-digit form", () => {
    facts({ dossier: dossier("165560125790") });
    screen.getByRole("button", { name: sv.parties.facts_empty_fetch });
  });

  it("offers no fetch by a foreign number with ten digits", () => {
    const { container } = facts({ dossier: dossier("BE5560125790") });
    expect(container.textContent).toBe("");
  });

  it("is nothing at all when the action is not offered", () => {
    const { container } = facts({ canWrite: false });
    expect(container.textContent).toBe("");
  });
});

describe("PartyDossier", () => {
  const drawer = (
    period: "12m" | "all",
    props: Partial<ComponentProps<typeof PartyDossier>> = {},
  ) => (
    <PartyDossier
      partyId="p1"
      period={period}
      canWrite
      busy={false}
      onClose={vi.fn()}
      onPromote={vi.fn()}
      onDismiss={vi.fn()}
      onMerge={vi.fn()}
      reloadKey={0}
      {...props}
    />
  );

  it("reads the party for the list's period, and offers a retry when the read failed", async () => {
    show(drawer("all"));
    fireEvent.click(await screen.findByRole("button", { name: "Försök igen" }));
    await vi.waitFor(() =>
      expect(requests()).toEqual([
        "/parties/p1?period=all",
        "/parties/p1?period=all",
      ]),
    );
  });

  it.each([
    ["165560125790", true],
    ["BE5560125790", false],
  ])(
    "fetching from the register for %s is offered: %s",
    async (orgNumber, offered) => {
      apiFetch.mockImplementation(async (path: string) =>
        path === "/parties/p1?period=all"
          ? Response.json({ data: dossier(orgNumber) })
          : new Response("{}", { status: 404 }),
      );
      show(drawer("all", { onFetchRegistry: vi.fn() }));
      fireEvent.keyDown(
        await screen.findByRole("button", { name: sv.parties.more_actions }),
        { key: "Enter" },
      );
      await screen.findByRole("menu");
      expect(
        screen.queryByRole("menuitem", { name: sv.parties.fetch_registry }) !==
          null,
      ).toBe(offered);
    },
  );

  it("reads again when the period changes", async () => {
    const view = show(drawer("12m"));
    await screen.findByRole("button", { name: "Försök igen" });
    view.rerender(
      <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
        {drawer("all")}
      </IntlProvider>,
    );
    await vi.waitFor(() =>
      expect(requests()).toContain("/parties/p1?period=all"),
    );
  });
});

describe("CustomerForm", () => {
  const form = (
    initialData: ComponentProps<typeof CustomerForm>["initialData"],
  ) => {
    const onSubmit = vi.fn(async () => {});
    const { container } = show(
      <CustomerForm
        onSubmit={onSubmit}
        isLoading={false}
        initialData={initialData}
      />,
    );
    fireEvent.submit(container.querySelector("form") as HTMLFormElement);
    return onSubmit;
  };

  it("refuses more than 50 days to a private person (konsumentkreditlagen)", async () => {
    const onSubmit = form({
      name: "Anna Exempel",
      customer_type: "individual",
      country: "SE",
      default_payment_terms: 60,
    });
    expect(
      await screen.findByText(
        sv.form_customer.payment_terms_private_max.replaceAll("{days}", "50"),
      ),
    ).toBeTruthy();
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it("clears a company number left on a private person, and blanks what the country does not have", async () => {
    const onSubmit = form({
      name: "Anna Exempel",
      customer_type: "individual",
      country: "SE",
      org_number: "556677-8899",
      address_state: "WA",
      invoice_reference: "  ",
      invoice_marking: "Projekt 7",
      default_payment_terms: 30,
    });
    await vi.waitFor(() => expect(onSubmit).toHaveBeenCalled());
    expect(onSubmit).toHaveBeenCalledWith(
      expect.objectContaining({
        org_number: "",
        address_state: "",
        invoice_reference: null,
        invoice_marking: "Projekt 7",
        invoice_send_way: null,
      }),
    );
  });

  it("lists a stored send way the company can no longer use", () => {
    form({
      name: "Exempel AB",
      customer_type: "swedish_business",
      country: "SE",
      default_payment_terms: 30,
      invoice_send_way: "kivra",
    } as never);
    expect(screen.getByText(sv.form_customer.send_way_label)).toBeTruthy();
    expect(screen.getAllByText("Kivra").length).toBeGreaterThan(0);
  });
});
