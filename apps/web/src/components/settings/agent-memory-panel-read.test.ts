/**
 * Port of Accounted's src/components/settings/__tests__/agent-memory-panel-read.test.ts (tenancy.delta.05).
 * Fortknox: the panel reads through apiFetch (the API's /agent/memory, Accounted's path without /api), so the
 * recorded call is apiFetch's.
 *
 * What the memory panel asks its route for. The plain list (beside the agent
 * picture) asks for the facts an agent is given, which leaves out a row a
 * later fact replaced; the full list asks as it always has.
 *
 * The panel reads in an effect, and a server render runs none: useEffect is
 * collected here and run by hand after the render, with the read recorded.
 */
import { createElement, type ReactElement } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { renderInLocale } from "@/tests/i18n-render";

const effects = vi.hoisted(() => ({ run: [] as Array<() => unknown> }));
vi.mock("react", async (importOriginal) => {
  const actual = await importOriginal<typeof import("react")>();
  return {
    ...actual,
    useEffect: (effect: () => unknown) => {
      effects.run.push(effect);
    },
  };
});
vi.mock("@/lib/hooks/use-can-write", () => ({
  useCanWrite: () => ({ canWrite: true }),
}));
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: () => {} }),
}));
const apiFetchMock = vi.hoisted(() =>
  vi.fn(
    async (_path: string) =>
      new Response(JSON.stringify({ data: [] }), { status: 200 }),
  ),
);
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch: apiFetchMock }));

import { AgentMemoryPanel, memoryListQuery } from "./AgentMemoryPanel";

/** The addresses the panel read when it was first shown. */
async function firstReads(plain: boolean): Promise<string[]> {
  effects.run = [];
  // The panel's props have a default, so its type is narrowed to a component that always takes them.
  const Panel: (props: { plain?: boolean }) => ReactElement = AgentMemoryPanel;
  renderInLocale(createElement(Panel, { plain }), "sv");
  await Promise.all(effects.run.map((effect) => effect()));
  return apiFetchMock.mock.calls.map(([path]) => path);
}

beforeEach(() => {
  apiFetchMock.mockClear();
});

describe("the read of the memory panel", () => {
  it("asks for the facts an agent is given in the plain list", async () => {
    expect(await firstReads(true)).toEqual(["/agent/memory?given=true"]);
  });

  it("asks as before in the full list", async () => {
    expect(await firstReads(false)).toEqual(["/agent/memory?"]);
  });
});

describe("memoryListQuery", () => {
  it("names the given facts, the hidden rows and the kind only when asked for", () => {
    expect(
      memoryListQuery({ given: false, includeDismissed: false, kind: "all" }),
    ).toBe("");
    expect(
      memoryListQuery({ given: true, includeDismissed: false, kind: "all" }),
    ).toBe("given=true");
    expect(
      memoryListQuery({ given: true, includeDismissed: true, kind: "all" }),
    ).toBe("given=true&include_dismissed=true");
    expect(
      memoryListQuery({
        given: false,
        includeDismissed: true,
        kind: "pattern",
      }),
    ).toBe("include_dismissed=true&kind=pattern");
  });
});
