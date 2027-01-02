// @vitest-environment jsdom
import { cleanup, render } from "@testing-library/react";
import type { ComponentType } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { DashboardContext } from "@/lib/dashboard/context";

/**
 * /agent-knowledge, where each old address lands. The expected places are the /agent-knowledge rows of Accounted's
 * src/app/(dashboard)/__tests__/agent-pages-lead-to-picture.test.ts, whose walk over every agent page is agent.web.06's.
 */
const mocks = vi.hoisted(() => ({
  context: vi.fn(),
  replace: vi.fn(),
  query: "",
}));
vi.mock("@/lib/dashboard/use-dashboard-context", () => ({
  useDashboardContext: () => mocks.context(),
}));
vi.mock("@/lib/navigation/redirect", () => ({
  useReplaceRedirect: (to: string | null) => mocks.replace(to),
}));
vi.mock("@/lib/navigation/use-search-params", () => ({
  useSearchParams: () => new URLSearchParams(mocks.query),
}));

const { Route } = await import("@/routes/_app/agent-knowledge");
// The router splits a page into its own chunk: load it before the first render.
await (
  Route.options.component as unknown as { preload?: () => Promise<void> }
).preload?.();

function landsOn(query: string, gate: Record<string, boolean>) {
  mocks.query = query;
  mocks.context.mockReturnValue({
    shell: "company",
    companyId: "company-1",
    navGate: gate,
  } as unknown as DashboardContext);
  const Page = Route.options.component as ComponentType;
  expect(render(<Page />).container.textContent).toBe("");
  return mocks.replace.mock.lastCall?.[0];
}

afterEach(cleanup);

describe("/agent-knowledge", () => {
  it.each([
    ["", "/wiki", "/wiki"],
    ["view=knowledge", "/wiki?view=map", "/rules"],
    ["view=facts", "/wiki?view=facts", "/wiki?view=facts"],
    ["view=memory", "/wiki?view=memory", "/wiki?view=memory"],
    ["view=skills", "/wiki?view=skills", "/wiki?view=knowledge"],
    ["view=nonsense", "/wiki", "/wiki"],
    ["view=memory&view=skills", "/wiki?view=memory", "/wiki?view=memory"],
  ])(
    "?%s leads to %s, and with the picture to %s",
    (query, without, withPicture) => {
      expect(landsOn(query, { arkivBrainEnabled: true })).toBe(without);
      expect(
        landsOn(query, { arkivBrainEnabled: true, agentPictureEnabled: true }),
      ).toBe(withPicture);
    },
  );

  it("waits for the context", () => {
    mocks.context.mockReturnValue(undefined);
    const Page = Route.options.component as ComponentType;
    render(<Page />);
    expect(mocks.replace).toHaveBeenLastCalledWith(null);
  });
});
