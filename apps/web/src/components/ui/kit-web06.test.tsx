// @vitest-environment jsdom
import { CreateDrawer } from "@fortknox/ui/components/create-drawer";
import { DoneChip } from "@fortknox/ui/components/done-chip";
import { FileDropzone } from "@fortknox/ui/components/file-dropzone";
import { FloatingBulkBar } from "@fortknox/ui/components/floating-bulk-bar";
import { RollingCount } from "@fortknox/ui/components/rolling-count";
import { StepBar } from "@fortknox/ui/components/step-bar";
import {
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
  RouterProvider,
} from "@tanstack/react-router";
import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import { FormSubmitRow } from "@/components/common/FormSubmitRow";
import { openCommandPalette } from "@/components/common/open-command-palette";
import { BulkSelectionBar } from "@/components/ui/bulk-selection-bar";
import { OpenOnParam } from "@/components/ui/open-on-param";
import { RecordAction, RecordHeader } from "@/components/ui/record-header";
import { ViewerLock } from "@/components/ui/viewer-lock";
import {
  type CompanyContextValue,
  CompanyProvider,
} from "@/contexts/CompanyContext";
import { useBulkSelection } from "@/lib/hooks/use-bulk-selection";
import { useMediaQuery } from "@/lib/hooks/use-media-query";
import { useOAuthPopup } from "@/lib/hooks/use-oauth-popup";
import sv from "@/messages/sv.json";

// Render checks of the files web_shell.web.06 ported that no Accounted test renders.

afterEach(cleanup);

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

function withIntl(node: ReactNode, company = COMPANY) {
  return (
    <IntlProvider locale="sv" messages={sv} onError={() => {}}>
      <CompanyProvider value={company}>{node}</CompanyProvider>
    </IntlProvider>
  );
}

/** Renders `node` as the page at `path` of a one-route router, with the providers. */
async function renderRouted(node: () => ReactNode, path = "/") {
  const root = createRootRoute();
  const page = createRoute({
    getParentRoute: () => root,
    path: "/",
    component: () => withIntl(node()),
  });
  const router = createRouter({
    routeTree: root.addChildren([page]),
    history: createMemoryHistory({ initialEntries: [path] }),
  });
  await act(async () => {
    render(<RouterProvider router={router} />);
  });
  return router;
}

describe("useBulkSelection", () => {
  it("drops rows that leave the view and never brings them back", () => {
    const { result, rerender } = renderHook(
      ({ ids }) => useBulkSelection(ids),
      { initialProps: { ids: ["a", "b", "c"] } },
    );
    act(() => result.current.selectAll());
    expect([...result.current.selectedIds]).toEqual(["a", "b", "c"]);
    expect(result.current.headerState).toBe(true);
    rerender({ ids: ["b"] });
    expect([...result.current.selectedIds]).toEqual(["b"]);
    rerender({ ids: ["a", "b", "c"] });
    expect([...result.current.selectedIds]).toEqual(["b"]);
    expect(result.current.headerState).toBe("indeterminate");
  });

  it("shift-click extends a range over the rendered rows; selectOnly, deselect and clear", () => {
    const { result } = renderHook(() => useBulkSelection(["a", "b", "c", "d"]));
    act(() => result.current.toggle("a"));
    act(() => result.current.toggle("c", true));
    expect([...result.current.selectedIds].sort()).toEqual(["a", "b", "c"]);
    act(() => result.current.selectOnly(["d", "hidden"]));
    expect([...result.current.selectedIds]).toEqual(["d"]);
    act(() => result.current.deselect(["d"]));
    expect(result.current.selectedIds.size).toBe(0);
    act(() => result.current.selectAll());
    act(() => result.current.clear());
    expect(result.current.headerState).toBe(false);
  });
});

describe("BulkSelectionBar", () => {
  function Bar({ ids }: { ids: string[] }) {
    const selection = useBulkSelection(ids);
    return (
      <>
        <button type="button" onClick={() => selection.toggle("a")}>
          pick
        </button>
        <BulkSelectionBar
          selection={selection}
          selectableCount={ids.length}
          countLabel="fakturor valda"
          selectAllLabel="Markera alla"
          clearLabel="Rensa"
        >
          <button type="button">Bokför</button>
        </BulkSelectionBar>
      </>
    );
  }

  it("renders nothing until a row is picked, then the count, the actions and the select links", () => {
    const { container } = render(<Bar ids={["a", "b"]} />);
    expect(container.querySelector("[data-page-bottom-bar]")).toBeNull();
    fireEvent.click(screen.getByText("pick"));
    const bar = container.querySelector("[data-page-bottom-bar]");
    expect(bar?.textContent).toContain("1 fakturor valda");
    expect(screen.getByText("Bokför")).toBeTruthy();
    fireEvent.click(screen.getByText("Markera alla"));
    expect(bar?.textContent).toContain("2 fakturor valda");
    // Everything visible is picked: "Markera alla" would do nothing.
    expect(screen.queryByText("Markera alla")).toBeNull();
    fireEvent.click(screen.getByText("Rensa"));
    expect(container.querySelector("[data-page-bottom-bar]")).toBeNull();
  });
});

describe("kit pieces", () => {
  it("FloatingBulkBar and StepBar mark themselves as page bottom bars", () => {
    const { container } = render(
      <>
        <FloatingBulkBar>bar</FloatingBulkBar>
        <StepBar note="Nästa steg">
          <button type="button">Skicka</button>
        </StepBar>
      </>,
    );
    expect(container.querySelectorAll("[data-page-bottom-bar]")).toHaveLength(
      2,
    );
    expect(container.textContent).toContain("Nästa steg");
  });

  it("DoneChip announces itself and draws its check", () => {
    const { container } = render(<DoneChip>Bokförd</DoneChip>);
    expect(screen.getByRole("status").textContent).toBe("Bokförd");
    expect(container.querySelector("svg.check-draw")).not.toBeNull();
  });

  it("RollingCount gives screen readers the plain number and rolls each digit", () => {
    const { container } = render(<RollingCount value={42.4} />);
    expect(container.querySelector(".sr-only")?.textContent).toBe("42");
    const columns = container.querySelectorAll(".roll-digit > span");
    expect(columns).toHaveLength(2);
    expect((columns[0] as HTMLElement).style.transform).toBe(
      "translateY(-4.6em)",
    );
    const negative = render(<RollingCount value={-3} />);
    expect(negative.container.querySelector(".sr-only")?.textContent).toBe("0");
  });

  it("FileDropzone opens the picker on Enter and hands over a dropped file", () => {
    const onFile = vi.fn();
    const { container } = render(
      <FileDropzone onFile={onFile} label="Välj SIE-fil">
        Släpp filen här
      </FileDropzone>,
    );
    const zone = screen.getByRole("button", { name: "Välj SIE-fil" });
    const input = container.querySelector(
      "input[type=file]",
    ) as HTMLInputElement;
    const click = vi.spyOn(input, "click");
    fireEvent.keyDown(zone, { key: "Enter" });
    expect(click).toHaveBeenCalledTimes(1);
    const file = new File(["#FLAGGA 0"], "bok.se");
    fireEvent.drop(zone, { dataTransfer: { files: [file] } });
    expect(onFile).toHaveBeenCalledWith(file);
  });

  it("CreateDrawer shows its footer only with a form to submit, and the refusal beside the primary", () => {
    render(
      withIntl(
        <CreateDrawer
          open
          onOpenChange={() => {}}
          title="Ny kund"
          formId="customer-form"
          submitLabel="Skapa kund"
          error="Kunden finns redan."
        >
          <form id="customer-form" />
        </CreateDrawer>,
      ),
    );
    const primary = screen.getByRole("button", { name: "Skapa kund" });
    expect(primary.getAttribute("form")).toBe("customer-form");
    expect(screen.getByRole("button", { name: "Avbryt" })).toBeTruthy();
    expect(screen.getByRole("alert").textContent).toBe("Kunden finns redan.");
  });
});

describe("viewer locks", () => {
  const viewer = { ...COMPANY, role: "viewer" };

  it("FormSubmitRow locks the primary for a viewer with the reason", () => {
    render(
      <FormSubmitRow
        canWrite={false}
        isLoading={false}
        label="Spara"
        savingLabel="Sparar..."
        viewerTitle="Endast läsbehörighet"
      />,
    );
    const button = screen.getByRole("button", { name: "Spara" });
    expect(button.hasAttribute("disabled")).toBe(true);
    expect(button.getAttribute("title")).toBe("Endast läsbehörighet");
  });

  it("ViewerLock disables the controls inside for a viewer and is inert for a writer", () => {
    const { container, unmount } = render(
      withIntl(
        <ViewerLock>
          <input aria-label="Namn" />
        </ViewerLock>,
        viewer,
      ),
    );
    const fieldset = container.querySelector("fieldset");
    expect(fieldset?.disabled).toBe(true);
    expect(fieldset?.title).toBe(sv.common.viewer_disabled_tooltip);
    unmount();
    const writer = render(
      withIntl(
        <ViewerLock>
          <input aria-label="Namn" />
        </ViewerLock>,
      ),
    );
    expect(writer.container.querySelector("fieldset")?.disabled).toBe(false);
  });

  it("RecordAction shows the lock in place of the icon for a viewer", () => {
    render(
      <RecordAction
        canWrite={false}
        lockedTitle="Låst"
        icon={<span>penna</span>}
        onClick={() => {}}
      >
        Redigera
      </RecordAction>,
    );
    const button = screen.getByRole("button");
    expect(button.getAttribute("title")).toBe("Låst");
    expect(button.textContent).not.toContain("penna");
  });
});

describe("routed pieces", () => {
  it("RecordHeader renders the way back, the title and the facts once in the bar and once below it", async () => {
    await renderRouted(() => (
      <RecordHeader
        parent={{ label: "Kunder", href: "/" }}
        title="Acme AB"
        facts="556677-8899"
        mask
      />
    ));
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe(
      "Acme AB",
    );
    expect(screen.getByRole("link", { name: "Kunder" })).toBeTruthy();
    expect(screen.getAllByText("556677-8899")).toHaveLength(2);
    expect(
      document.querySelector(".page-header.page-header-wrap"),
    ).not.toBeNull();
  });

  it("OpenOnParam opens once and drops the parameter from the URL", async () => {
    const onOpen = vi.fn();
    const router = await renderRouted(
      () => <OpenOnParam param="new" onOpen={onOpen} />,
      "/?new&tab=b",
    );
    expect(onOpen).toHaveBeenCalledTimes(1);
    expect(router.state.location.searchStr).toBe("?tab=b");
  });
});

describe("browser hooks", () => {
  it("openCommandPalette sends the palette's own key", () => {
    const seen = vi.fn();
    const listener = (e: KeyboardEvent) => seen(e.key, e.metaKey);
    document.addEventListener("keydown", listener);
    openCommandPalette();
    document.removeEventListener("keydown", listener);
    expect(seen).toHaveBeenCalledWith("k", true);
  });

  it("useMediaQuery follows the window's media query", () => {
    const listeners = new Set<() => void>();
    let matches = false;
    window.matchMedia = ((query: string) => ({
      get matches() {
        return matches;
      },
      media: query,
      addEventListener: (_: string, cb: () => void) => listeners.add(cb),
      removeEventListener: (_: string, cb: () => void) => listeners.delete(cb),
    })) as unknown as typeof window.matchMedia;
    const { result } = renderHook(() => useMediaQuery("(max-width: 767px)"));
    expect(result.current).toBe(false);
    act(() => {
      matches = true;
      for (const cb of listeners) cb();
    });
    expect(result.current).toBe(true);
  });

  it("useOAuthPopup hands over only the opened window's message", () => {
    const onMessage = vi.fn();
    const { result } = renderHook(() => useOAuthPopup(onMessage));
    const popup = {} as Window;
    result.current.current = popup;
    act(() => {
      window.dispatchEvent(
        new MessageEvent("message", {
          data: { ok: true },
          origin: window.location.origin,
          source: popup as unknown as MessageEventSource,
        }),
      );
      window.dispatchEvent(
        new MessageEvent("message", {
          data: { ok: false },
          origin: window.location.origin,
        }),
      );
    });
    expect(onMessage).toHaveBeenCalledTimes(1);
    expect(onMessage).toHaveBeenCalledWith({ ok: true });
  });
});
