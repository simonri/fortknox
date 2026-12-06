// @vitest-environment jsdom

import { TooltipProvider } from "@fortknox/ui/components/tooltip-provider";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { PickerCompany } from "@/components/settings/CompanyPickerList";
import { InvoiceSenderDomainSettings } from "@/components/settings/InvoiceSenderDomainSettings";
import { keyCompaniesPatchBody } from "@/components/settings/KeyCompaniesDialog";
import { McpConnectionsPanel } from "@/components/settings/McpConnectionsPanel";
import { OAuthClientsPanel } from "@/components/settings/OAuthClientsPanel";
import { PalettePicker } from "@/components/settings/PalettePicker";
import {
  type CompanyContextValue,
  CompanyProvider,
} from "@/contexts/CompanyContext";
import { getBranding } from "@/lib/branding/service";
import { claudeConnectorLink } from "@/lib/onboarding/checklist";
import type { Palette } from "@/lib/theme/palettes";
import sv from "@/messages/sv.json";

/**
 * Fortknox-only cases (Accounted had no test for these tenancy.web.04 components): the company-reach PATCH body,
 * the palette radiogroup's arrow keys, the sender-domain section staying invisible without the route or the role,
 * the OAuth client list dropping revoked rows, and the empty connections hero linking Claude to the MCP resource URL.
 */

const COMPANY: CompanyContextValue = {
  company: { id: "c1", name: "Acme AB", entity_type: "aktiebolag" },
  role: "owner",
  companies: [],
  isTeamMember: false,
  team: null,
  isSandbox: false,
  capabilities: [],
  assistantAvailable: true,
  trialEndsAt: null,
  entitlementState: "paid",
  trialExpiredAt: null,
};

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

const requested: string[] = [];
let respond: (path: string) => Response = () => json({ data: null });

beforeEach(() => {
  requested.length = 0;
  respond = () => json({ data: null });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(input instanceof Request ? input.url : String(input));
      requested.push(url.pathname);
      return respond(url.pathname);
    }),
  );
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

async function renderWith(node: ReactNode, company = COMPANY) {
  render(
    <IntlProvider locale="sv" messages={sv} onError={() => {}}>
      <CompanyProvider value={company}>
        <TooltipProvider>{node}</TooltipProvider>
      </CompanyProvider>
    </IntlProvider>,
  );
  // Let the mount effects' requests settle.
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

const COMPANIES: PickerCompany[] = [
  { company_id: "a", name: "A AB", is_active: true },
  { company_id: "b", name: "B AB", is_active: false },
  { company_id: "c", name: "C AB", is_active: false },
];

describe("KeyCompaniesDialog PATCH body", () => {
  it("sends null for every company at read and write", () => {
    expect(
      keyCompaniesPatchBody(COMPANIES, new Set(["c", "a", "b"]), new Set()),
    ).toEqual({ company_ids: null, read_only_company_ids: [] });
  });

  it("sends the list in picker order for a strict subset", () => {
    expect(
      keyCompaniesPatchBody(COMPANIES, new Set(["c", "a"]), new Set()),
    ).toEqual({ company_ids: ["a", "c"], read_only_company_ids: [] });
  });

  it("sends the full list when a company is read-only", () => {
    expect(
      keyCompaniesPatchBody(
        COMPANIES,
        new Set(["a", "b", "c"]),
        new Set(["b"]),
      ),
    ).toEqual({ company_ids: ["a", "b", "c"], read_only_company_ids: ["b"] });
  });
});

describe("PalettePicker", () => {
  const labels: Record<Palette, string> = {
    neutral: "Neutral",
    indigo: "Indigo",
    forest: "Skog",
    sand: "Sand",
  };

  it("wraps the arrow keys in both directions", async () => {
    const onChange = vi.fn();
    await renderWith(
      <PalettePicker
        value="sand"
        onChange={onChange}
        labels={labels}
        aria-label="Palett"
      />,
    );
    const group = screen.getByRole("radiogroup", { name: "Palett" });
    fireEvent.keyDown(group, { key: "ArrowRight" });
    expect(onChange).toHaveBeenLastCalledWith("neutral");
    fireEvent.keyDown(group, { key: "ArrowUp" });
    expect(onChange).toHaveBeenLastCalledWith("forest");
    fireEvent.keyDown(group, { key: "Enter" });
    expect(onChange).toHaveBeenCalledTimes(2);
    expect(
      screen.getByRole("radio", { name: "Sand" }).getAttribute("aria-checked"),
    ).toBe("true");
  });

  it("wraps backwards from the first palette to the last", async () => {
    const onChange = vi.fn();
    await renderWith(
      <PalettePicker
        value="neutral"
        onChange={onChange}
        labels={labels}
        aria-label="Palett"
      />,
    );
    fireEvent.keyDown(screen.getByRole("radiogroup"), { key: "ArrowLeft" });
    expect(onChange).toHaveBeenLastCalledWith("sand");
  });
});

describe("InvoiceSenderDomainSettings", () => {
  it("renders nothing when the route answers 404", async () => {
    respond = () => json({ error: "not found" }, 404);
    await renderWith(<InvoiceSenderDomainSettings companyName="Acme AB" />);
    expect(requested).toEqual(["/extensions/ext/email/sending-domain"]);
    expect(screen.queryByText(sv.settings_invoice_sender_domain.heading)).toBe(
      null,
    );
  });

  it("asks nothing and renders nothing for a member", async () => {
    await renderWith(<InvoiceSenderDomainSettings companyName="Acme AB" />, {
      ...COMPANY,
      role: "member",
    });
    expect(requested).toEqual([]);
    expect(screen.queryByText(sv.settings_invoice_sender_domain.heading)).toBe(
      null,
    );
  });

  it("renders nothing when the read answers that the company has no grant", async () => {
    respond = () => json({ available: false });
    await renderWith(<InvoiceSenderDomainSettings companyName="Acme AB" />);
    expect(screen.queryByText(sv.settings_invoice_sender_domain.heading)).toBe(
      null,
    );
  });

  it("shows the claim form when the company holds the grant", async () => {
    respond = () => json({ data: null });
    await renderWith(<InvoiceSenderDomainSettings companyName="Acme AB" />);
    expect(
      screen.getByText(sv.settings_invoice_sender_domain.heading),
    ).toBeTruthy();
    expect(screen.getByPlaceholderText("dittbolag.se")).toBeTruthy();
  });
});

describe("OAuthClientsPanel", () => {
  it("lists the live clients over GET /settings/oauth-clients", async () => {
    respond = () =>
      json({
        data: [
          {
            id: "o1",
            client_name: "Min agent",
            redirect_uri: "https://agent.example/cb",
            created_at: "2026-03-01T00:00:00Z",
            revoked_at: null,
          },
          {
            id: "o2",
            client_name: "Gammal agent",
            redirect_uri: "https://old.example/cb",
            created_at: "2026-01-01T00:00:00Z",
            revoked_at: "2026-02-01T00:00:00Z",
          },
        ],
      });
    await renderWith(<OAuthClientsPanel />);
    expect(requested).toEqual(["/settings/oauth-clients"]);
    expect(screen.getByText("Min agent")).toBeTruthy();
    expect(screen.queryByText("Gammal agent")).toBe(null);
  });
});

const MCP_RESOURCE = "https://api.fortknox.example/mcp";

describe("McpConnectionsPanel", () => {
  it("shows the Claude hero with nothing connected, linking the MCP resource URL GET /v1/mcp-connector answers", async () => {
    respond = (path) =>
      path === "/v1/mcp-connector"
        ? json({ url: MCP_RESOURCE })
        : json({ data: null });
    await renderWith(
      <McpConnectionsPanel
        keys={[]}
        isLoading={false}
        onRevoke={async () => {}}
      />,
    );
    expect(screen.getByText(sv.settings_api_keys.hero_title)).toBeTruthy();
    const link = screen.getByRole("link", {
      name: sv.settings_api_keys.connect_to_claude,
    });
    expect(link.getAttribute("href")).toBe(
      claudeConnectorLink({
        origin: MCP_RESOURCE,
        appName: getBranding().appName,
      }),
    );
  });

  it("lists a hand-made key with its prefix and no hero", async () => {
    await renderWith(
      <McpConnectionsPanel
        keys={[
          {
            id: "k1",
            key_prefix: "gnubok_sk_ab12",
            name: "Min nyckel",
            scopes: [],
            rate_limit_rpm: 60,
            last_used_at: null,
            revoked_at: null,
            created_at: new Date().toISOString(),
            source: "manual",
          },
        ]}
        isLoading={false}
        onRevoke={async () => {}}
      />,
    );
    expect(screen.queryByText(sv.settings_api_keys.hero_title)).toBe(null);
    expect(screen.getByText("Min nyckel")).toBeTruthy();
    expect(screen.getByText("gnubok_sk_ab12...")).toBeTruthy();
  });

  const row = (over: Record<string, unknown>) => ({
    id: "k",
    key_prefix: "gnubok_sk_x",
    name: "Nyckel",
    scopes: [],
    rate_limit_rpm: 60,
    last_used_at: null,
    revoked_at: null,
    created_at: "2026-01-04T10:00:00Z",
    source: "signin" as const,
    client: "claude",
    ...over,
  });

  it("keeps the Claude hero over a colleague's connection and names its owner", async () => {
    await renderWith(
      <McpConnectionsPanel
        keys={[row({ id: "c1", is_own: false, owner_name: "Anna Andersson" })]}
        isLoading={false}
        onRevoke={async () => {}}
      />,
    );
    expect(screen.getByText(sv.settings_api_keys.hero_title_own)).toBeTruthy();
    expect(
      screen.getByText(
        sv.settings_api_keys.badge_colleague_named.replace(
          "{name}",
          "Anna Andersson",
        ),
      ),
    ).toBeTruthy();
  });

  it("dates two rows that carry the same name", async () => {
    await renderWith(
      <McpConnectionsPanel
        keys={[row({ id: "a" }), row({ id: "b" })]}
        isLoading={false}
        onRevoke={async () => {}}
      />,
    );
    expect(screen.getAllByText(/^sedan /)).toHaveLength(2);
  });

  it("says the connections could not be read instead of offering the hero", async () => {
    const onRetry = vi.fn();
    await renderWith(
      <McpConnectionsPanel
        keys={[]}
        isLoading={false}
        loadFailed
        onRetry={onRetry}
        onRevoke={async () => {}}
      />,
    );
    expect(
      screen.getByText(sv.settings_api_keys.connections_load_failed),
    ).toBeTruthy();
    expect(screen.queryByText(sv.settings_api_keys.hero_title)).toBe(null);
  });
});
