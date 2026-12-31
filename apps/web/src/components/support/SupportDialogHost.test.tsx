// @vitest-environment jsdom
/** workspace.web.01 (no Accounted test renders the host): `?support=1` opens the dialog on the tickets, once. */
import {
  createMemoryHistory,
  createRootRoute,
  createRouter,
  RouterProvider,
} from "@tanstack/react-router";
import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

const link = vi.hoisted(() => ({
  props: null as null | {
    variant?: string;
    open?: boolean;
    assistant?: boolean;
    onOpenChange?: (open: boolean) => void;
  },
}));
vi.mock("@/components/ui/support-link", () => ({
  SupportLink: (props: NonNullable<typeof link.props>) => {
    link.props = props;
    return <p>{props.open ? "öppen" : "stängd"}</p>;
  },
}));

import { SupportDialogHost } from "./SupportDialogHost";

async function visit(url: string) {
  window.history.replaceState({ __TSR_index: 3 }, "", url);
  const router = createRouter({
    routeTree: createRootRoute({ component: SupportDialogHost }),
    history: createMemoryHistory({ initialEntries: [url] }),
  });
  render(<RouterProvider router={router} />);
  await screen.findByText(/öppen|stängd/);
}

afterEach(cleanup);

describe("SupportDialogHost", () => {
  it("opens the tickets from the mail's link, never the assistant", async () => {
    await visit("/?support=1");
    expect(screen.getByText("öppen")).toBeTruthy();
    expect(link.props).toMatchObject({ variant: "hidden", assistant: false });
  });

  it("clears only its own parameter when the dialog closes, and keeps the history entry's state", async () => {
    await visit("/kunder?sida=2&support=1#rad");
    act(() => link.props?.onOpenChange?.(false));
    expect(screen.getByText("stängd")).toBeTruthy();
    expect(
      window.location.pathname + window.location.search + window.location.hash,
    ).toBe("/kunder?sida=2#rad");
    expect(window.history.state).toEqual({ __TSR_index: 3 });
  });

  it.each(["/", "/?support=0"])("stays closed on %s", async (url) => {
    await visit(url);
    expect(screen.getByText("stängd")).toBeTruthy();
  });
});
