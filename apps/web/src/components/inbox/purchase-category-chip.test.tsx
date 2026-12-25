// @vitest-environment jsdom
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { type ComponentProps, StrictMode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";
import { PurchaseCategoryChip } from "./PurchaseCategoryChip";

/**
 * purchasing.web.05 (Accounted renders neither component in a test): the chip's reading, and the dialog's search,
 * keyboard and save over PUT /extensions/ext/invoice-inbox/items/{id}/purchase-category.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const toast = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));

const VERSION = "pc-2026-10" as const;
const taxi = {
  code: "expense.travel.taxi",
  source: "lines",
  level: "Trolig",
  version: VERSION,
} as const;
const t = sv.purchase_category_picker;

function chip(
  props: Partial<ComponentProps<typeof PurchaseCategoryChip>> = {},
) {
  return render(
    <StrictMode>
      <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
        <PurchaseCategoryChip itemId="item-1" value={taxi} {...props} />
      </IntlProvider>
    </StrictMode>,
  );
}

beforeEach(() => {
  Element.prototype.scrollIntoView = vi.fn();
  window.matchMedia = vi.fn().mockReturnValue({
    matches: false,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  });
});
afterEach(() => {
  cleanup();
  apiFetch.mockReset();
  toast.mockReset();
});

const answer = (body: unknown, status = 200) =>
  apiFetch.mockResolvedValue(new Response(JSON.stringify(body), { status }));

describe("PurchaseCategoryChip", () => {
  it("reads the category with its level, and offers no change once locked", () => {
    chip({ locked: true });
    expect(screen.getByText("Taxi")).toBeTruthy();
    expect(screen.getByText(t.level_likely)).toBeTruthy();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("shows a code this build does not know as itself", () => {
    chip({ value: { ...taxi, code: "expense.new.thing" as never } });
    expect(screen.getByText("expense.new.thing")).toBeTruthy();
  });

  it("offers what it reads and the alternatives under Förslag, each once", () => {
    chip({
      alternatives: [
        { code: "expense.travel.train", source: "counterparty" },
        { code: "expense.travel.taxi", source: "account" },
      ],
    });
    fireEvent.click(screen.getByRole("button"));
    const group = screen.getByRole("group", { name: t.suggestions });
    expect(
      [...group.querySelectorAll('[role="option"]')].map((o) => o.textContent),
    ).toEqual([
      `Taxi${t.level_likely}`,
      `Tåg, buss och kollektivtrafik${t.source_counterparty}`,
    ]);
  });

  it("saves the searched category on Enter twice, for this underlag alone", async () => {
    const onChange = vi.fn();
    const saved = {
      code: "expense.equipment.furniture",
      source: "person",
      level: "Ditt val",
      version: VERSION,
    };
    answer({ data: { purchase_category: saved } });
    chip({ onChange, supplierName: "Kontorsbolaget" });
    fireEvent.click(screen.getByRole("button"));
    const search = screen.getByRole("combobox");
    await waitFor(() => expect(document.activeElement).toBe(search));
    fireEvent.change(search, { target: { value: "stol" } });
    fireEvent.keyDown(search, { key: "Enter" });
    expect(apiFetch).not.toHaveBeenCalled();
    fireEvent.keyDown(search, { key: "Enter" });
    await waitFor(() => expect(onChange).toHaveBeenCalledWith(saved));
    expect(apiFetch).toHaveBeenCalledTimes(1);
    const [path, init] = apiFetch.mock.calls[0] as [string, RequestInit];
    expect(path).toBe(
      "/extensions/ext/invoice-inbox/items/item-1/purchase-category",
    );
    expect(init.method).toBe("PUT");
    expect(JSON.parse(init.body as string)).toEqual({
      code: "expense.equipment.furniture",
    });
    expect(screen.getByText(t.level_person)).toBeTruthy();
  });

  it("sends every_time when the box for the supplier is ticked", async () => {
    answer({ data: { purchase_category: taxi } });
    chip({ supplierName: "Taxi AB" });
    fireEvent.click(screen.getByRole("button"));
    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(screen.getByRole("button", { name: t.save }));
    await waitFor(() => expect(apiFetch).toHaveBeenCalled());
    expect(JSON.parse(apiFetch.mock.calls[0]?.[1].body)).toEqual({
      code: "expense.travel.taxi",
      every_time: true,
    });
  });

  it("keeps the dialog and the reading when the save is refused", async () => {
    answer({}, 500);
    const onChange = vi.fn();
    chip({ onChange });
    fireEvent.click(screen.getByRole("button"));
    fireEvent.click(screen.getByRole("button", { name: t.save }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        expect.objectContaining({ variant: "destructive" }),
      ),
    );
    expect(screen.getByRole("dialog")).toBeTruthy();
    expect(onChange).not.toHaveBeenCalled();
  });
});
