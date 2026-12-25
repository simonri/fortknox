// @vitest-environment jsdom
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import type { ComponentProps } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DeadlineForm } from "@/components/deadlines/DeadlineForm";
import { todayIsoStockholm } from "@/lib/dates/iso";
import sv from "@/messages/sv.json";
import type { Deadline } from "@/types";

/** tax.web.01 (no Accounted test of it): what the form opens with, the values it sends and the confirmed delete. */

const access = vi.hoisted(() => ({ canWrite: true }));
vi.mock("@/lib/hooks/use-can-write", () => ({
  useCanWrite: () => access,
}));

const props = {
  open: true,
  onOpenChange: vi.fn(),
  onSubmit: vi.fn(async () => {}),
  onDelete: vi.fn(),
  customers: [{ id: "k1", name: "Kund AB" }],
};
const form = (extra: Partial<ComponentProps<typeof DeadlineForm>> = {}) =>
  render(
    <IntlProvider locale="sv" messages={sv}>
      <DeadlineForm {...props} {...extra} />
    </IntlProvider>,
  );
const field = (label: string) =>
  screen.getByLabelText(label) as HTMLInputElement;
const button = (name: string) =>
  screen.getByRole("button", { name }) as HTMLButtonElement;
const press = (name: string) =>
  act(async () => {
    fireEvent.click(button(name));
  });

const SAVED: Partial<Deadline> = {
  id: "d1",
  title: "Årsstämma",
  due_date: "2026-12-03",
  due_time: "10:30",
  deadline_type: "report",
  priority: "important",
  customer_id: "k1",
  notes: "Ta med protokollet",
  source: "system",
};

beforeEach(() => {
  access.canWrite = true;
  vi.clearAllMocks();
});
afterEach(cleanup);

describe("DeadlineForm", () => {
  it("opens a new one today, or on the day asked for, and sends empty fields as null", async () => {
    form();
    expect(screen.getByText("Ny deadline")).toBeTruthy();
    expect(field("Datum *").value).toBe(todayIsoStockholm());
    expect(button("Skapa").disabled).toBe(true);
    cleanup();

    form({ initialDate: new Date(2026, 11, 3) });
    expect(field("Datum *").value).toBe("2026-12-03");
    fireEvent.change(field("Titel *"), { target: { value: "Leverans" } });
    await press("Skapa");
    expect(props.onSubmit).toHaveBeenCalledExactlyOnceWith({
      title: "Leverans",
      due_date: "2026-12-03",
      due_time: null,
      deadline_type: "other",
      priority: "normal",
      customer_id: null,
      notes: null,
    });
  });

  it("edits a saved one and sends only the fields it manages", async () => {
    form({ initialData: SAVED });
    expect(screen.getByText("Redigera deadline")).toBeTruthy();
    expect(
      screen.getAllByRole("combobox").map((box) => box.textContent),
    ).toEqual(["Rapport", "Viktig", ""]);
    expect(field("Kund (valfritt)").value).toBe("Kund AB");
    fireEvent.change(field("Anteckningar (valfritt)"), {
      target: { value: "" },
    });
    await press("Spara");
    expect(props.onSubmit).toHaveBeenCalledExactlyOnceWith({
      title: "Årsstämma",
      due_date: "2026-12-03",
      due_time: "10:30",
      deadline_type: "report",
      priority: "important",
      customer_id: "k1",
      notes: null,
    });
  });

  it("deletes a saved one once confirmed, and never offers it for a new one", async () => {
    form({ initialData: SAVED });
    await press("Ta bort");
    expect(props.onDelete).not.toHaveBeenCalled();
    await press("Ta bort");
    expect(props.onDelete).toHaveBeenCalledExactlyOnceWith(SAVED);
    expect(props.onOpenChange).toHaveBeenCalledWith(false);
    cleanup();
    form();
    expect(screen.queryByRole("button", { name: "Ta bort" })).toBeNull();
  });

  it("holds the save while it is sent, and from a reader", async () => {
    let answer = () => {};
    props.onSubmit.mockImplementationOnce(
      () =>
        new Promise<void>((resolve) => {
          answer = resolve;
        }),
    );
    form({ initialData: SAVED });
    await press("Spara");
    expect(button("Sparar...").disabled).toBe(true);
    await act(async () => answer());
    expect(button("Spara").disabled).toBe(false);
    cleanup();
    access.canWrite = false;
    form({ initialData: SAVED });
    expect(button("Spara").disabled).toBe(true);
  });
});
