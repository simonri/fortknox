// @vitest-environment jsdom
import { useToast } from "@fortknox/ui/hooks/use-toast";
import {
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
  Outlet,
  RouterProvider,
} from "@tanstack/react-router";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { forwardRef, type ReactNode, useImperativeHandle } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ExtensionDefinition } from "@/lib/extensions/types";
import sv from "@/messages/sv.json";

// The workspace page's states (Accounted's /e/[sector]/[slug] mounts them; the workspace module ports that page),
// the workspace loader and the migration theater. Accounted had no tests of these components.

const signOut = vi.fn();
const reloadTo = vi.fn();
vi.mock("@/lib/auth/sign-out", () => ({
  signOut: () => signOut(),
  reloadTo: (destination: string) => reloadTo(destination),
}));

const canvas = { spawn: vi.fn(), feed: vi.fn(), pulse: vi.fn() };
vi.mock("@/components/import/TheaterCanvas", () => ({
  default: forwardRef(function FakeCanvas(_props: unknown, ref) {
    useImperativeHandle(ref, () => canvas);
    return <div data-testid="canvas" />;
  }),
}));

const { ExtensionSandboxLockState } = await import(
  "./ExtensionSandboxLockState"
);
const { ExtensionUpsellState } = await import("./ExtensionUpsellState");
const { default: ExtensionWorkspaceLoader } = await import(
  "./ExtensionWorkspaceLoader"
);
const { default: ArcimMigrationTheater } = await import(
  "./general/ArcimMigrationTheater"
);

beforeEach(() => {
  window.matchMedia = (query: string) =>
    ({
      matches: false,
      media: query,
      addEventListener: () => {},
      removeEventListener: () => {},
    }) as unknown as MediaQueryList;
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.useRealTimers();
});

function Toasts() {
  const { toasts } = useToast();
  return (
    <ul>
      {toasts.map((t) => (
        <li key={t.id}>{t.title}</li>
      ))}
    </ul>
  );
}

async function renderInRouter(ui: () => ReactNode) {
  const root = createRootRoute({ component: Outlet });
  const router = createRouter({
    routeTree: root.addChildren([
      createRoute({
        getParentRoute: () => root,
        path: "/e/general/invoice-inbox",
        component: () => (
          <>
            {ui()}
            <Toasts />
          </>
        ),
      }),
      createRoute({
        getParentRoute: () => root,
        path: "/register",
        component: () => <p>Registrera dig</p>,
      }),
    ]),
    history: createMemoryHistory({
      initialEntries: ["/e/general/invoice-inbox"],
    }),
  });
  render(
    <IntlProvider locale="sv" messages={sv} onError={() => {}}>
      <RouterProvider router={router} />
    </IntlProvider>,
  );
  await act(() => router.load());
  return router;
}

const lockState = () => (
  <ExtensionSandboxLockState
    iconName="Inbox"
    title="Fakturainkorg är låst i sandlådan"
    description="Fånga leverantörsfakturor"
    note="Skapa ett konto"
    ctaLabel="Skapa konto"
  />
);

describe("ExtensionSandboxLockState", () => {
  it("signs the session out, then loads /register as a full page", async () => {
    signOut.mockResolvedValue({ error: null });
    await renderInRouter(lockState);

    fireEvent.click(await screen.findByText("Skapa konto"));

    await waitFor(() => expect(reloadTo).toHaveBeenCalledWith("/register"));
    expect(signOut).toHaveBeenCalledTimes(1);
  });

  it("stays put with an error toast and a usable button when the sign-out fails", async () => {
    signOut.mockResolvedValue({ error: new Error("nätverk") });
    const router = await renderInRouter(lockState);

    const button = (await screen.findByText(
      "Skapa konto",
    )) as HTMLButtonElement;
    fireEvent.click(button);

    expect(
      await screen.findByText(sv.extensions.sandbox_locked_signout_error_title),
    ).toBeTruthy();
    expect(router.state.location.pathname).toBe("/e/general/invoice-inbox");
    expect(reloadTo).not.toHaveBeenCalled();
    await waitFor(() => expect(button.disabled).toBe(false));
  });

  it("renders the title, description and note", async () => {
    await renderInRouter(lockState);

    expect(
      await screen.findByText("Fakturainkorg är låst i sandlådan"),
    ).toBeTruthy();
    expect(screen.getByText("Fånga leverantörsfakturor")).toBeTruthy();
    expect(screen.getByText("Skapa ett konto")).toBeTruthy();
  });
});

describe("ExtensionUpsellState", () => {
  it("links the CTA to the billing settings", async () => {
    await renderInRouter(() => (
      <ExtensionUpsellState
        iconName="Inbox"
        title="Uppgradera"
        description="Kräver AI"
        ctaLabel="Se planer"
        ctaHref="/settings/billing"
      />
    ));

    const cta = await screen.findByText("Se planer");
    expect(cta.closest("a")?.getAttribute("href")).toBe("/settings/billing");
  });
});

const definition: ExtensionDefinition = {
  slug: "mcp-server",
  name: "MCP-server",
  sector: "general",
  category: "operations",
  icon: "Monitor",
  dataPattern: "core",
  description: "d",
  longDescription: "ld",
};

describe("ExtensionWorkspaceLoader", () => {
  it("pads the shell with Accounted's canvas (PADDED_CANVAS_CLASS, a value stub of MainContainer)", async () => {
    const { PADDED_CANVAS_CLASS } = await import(
      "@/components/dashboard/MainContainer"
    );
    expect(PADDED_CANVAS_CLASS).toBe("px-4 pb-8 pt-4 md:px-6");
  });

  it("renders the background-service state inside the shell for an extension without a workspace", () => {
    render(
      <IntlProvider locale="sv" messages={sv} onError={() => {}}>
        <ExtensionWorkspaceLoader
          sector="general"
          slug="mcp-server"
          definition={definition}
          userId="u1"
        />
      </IntlProvider>,
    );

    expect(screen.getByText("MCP-server")).toBeTruthy();
    expect(screen.getByText("Bakgrundstjänst")).toBeTruthy();
    expect(
      screen.getByText(
        "MCP-server körs i bakgrunden och har ingen egen vy. Du kan hantera inställningar under Inställningar.",
      ),
    ).toBeTruthy();
  });
});

describe("ArcimMigrationTheater", () => {
  const model = {
    companyName: "Acme AB",
    years: [],
    buckets: [],
    accounts: [],
    counterparties: [],
    totalVouchers: 0,
    totalCounterparties: 0,
  };

  it("prints each distinct step label once, keeps the last six and shows the progress", () => {
    const { rerender } = render(
      <ArcimMigrationTheater
        model={model}
        currentStep="Startar"
        progress={0}
      />,
    );
    rerender(
      <ArcimMigrationTheater
        model={model}
        currentStep="Startar"
        progress={1}
      />,
    );
    for (let i = 1; i <= 6; i++) {
      rerender(
        <ArcimMigrationTheater
          model={model}
          currentStep={`fil ${i} av 6`}
          progress={i * 10}
        />,
      );
    }

    const lines = screen.getAllByRole("listitem").map((li) => li.textContent);
    expect(lines).toEqual([
      "fil 1 av 6",
      "fil 2 av 6",
      "fil 3 av 6",
      "fil 4 av 6",
      "fil 5 av 6",
      "fil 6 av 6",
    ]);
    expect(screen.getByText("60%")).toBeTruthy();
  });

  it("attaches counterparty waves past the 55% handoff and pulses at reconciliation", () => {
    const { rerender } = render(
      <ArcimMigrationTheater
        model={model}
        currentStep="Importerar kunder"
        progress={60}
      />,
    );
    rerender(
      <ArcimMigrationTheater
        model={model}
        currentStep="Stämmer av"
        progress={96}
      />,
    );

    expect(canvas.spawn).toHaveBeenCalledWith("counterparty", 0);
    expect(canvas.spawn).toHaveBeenCalledWith("counterparty", 1);
    expect(canvas.feed).toHaveBeenCalledWith(900);
    expect(canvas.pulse).toHaveBeenCalledTimes(1);
  });

  it("counts the elapsed seconds", () => {
    vi.useFakeTimers();
    render(<ArcimMigrationTheater model={model} currentStep="" progress={0} />);

    act(() => vi.advanceTimersByTime(3000));

    expect(screen.getByText("3s")).toBeTruthy();
  });
});
