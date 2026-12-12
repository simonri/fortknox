// @vitest-environment jsdom
/**
 * LineDimensionFields over the session-cached registry (ledger.web.01; Accounted had no component test). The registry
 * hook is mocked: the fields fall back to the seeded 1/6 pair while it is empty, and otherwise list the active
 * dimensions by sort_order, then SIE number, under their registry names.
 */
import { cleanup, render as renderInDom, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";

const registry = vi.hoisted(() => ({ dimensions: [] as unknown[] }));
vi.mock("@/lib/reference-data/hooks", () => ({
  useDimensions: () => ({
    dimensions: registry.dimensions,
    isLoading: false,
    error: undefined,
    refresh: async () => undefined,
  }),
}));

import LineDimensionFields from "./LineDimensionFields";

// The pickers (DimensionCombobox) read the dimensions catalogue.
function render(ui: ReactNode) {
  return renderInDom(
    <IntlProvider locale="sv" messages={sv}>
      {ui}
    </IntlProvider>,
  );
}

afterEach(() => {
  cleanup();
  registry.dimensions = [];
});

function dim(
  id: string,
  sie_dim_no: number,
  name: string,
  sort_order: number,
  is_active = true,
) {
  return { id, sie_dim_no, name, sort_order, is_active, values: [] };
}

describe("LineDimensionFields", () => {
  it("renders the seeded Kostnadsställe/Projekt pair while the registry is empty", () => {
    render(
      <LineDimensionFields dimensions={{ "1": "100" }} onChange={() => {}} />,
    );
    expect(
      screen.getAllByText(/Kostnadsställe|Projekt/).map((n) => n.textContent),
    ).toEqual(["Kostnadsställe", "Projekt"]);
    expect(
      screen.getAllByRole("textbox").map((i) => (i as HTMLInputElement).value),
    ).toEqual(["100", ""]);
  });

  it("lists active registry dimensions by sort_order then SIE number", () => {
    registry.dimensions = [
      dim("r", 20, "Region", 100),
      dim("p", 6, "Projekt", 20),
      dim("k", 1, "Kostnadsställe", 10),
      dim("x", 21, "Arkiverad", 5, false),
      dim("a", 19, "Avdelning", 100),
    ];
    render(<LineDimensionFields dimensions={{}} onChange={() => {}} />);
    expect(
      screen
        .getAllByText(/Region|Projekt|Kostnadsställe|Arkiverad|Avdelning/)
        .map((n) => n.textContent),
    ).toEqual(["Kostnadsställe", "Projekt", "Avdelning", "Region"]);
  });
});
