// @vitest-environment jsdom
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DeadlineList } from "@/components/deadlines/DeadlineList";
import { formatDateISO } from "@/lib/calendar/utils";
import sv from "@/messages/sv.json";
import type { Deadline } from "@/types";

/** tax.web.01 (no Accounted test of it): the sections, the skattekonto group, the type seg and what each row asks for. */

const access = vi.hoisted(() => ({ canWrite: true }));
vi.mock("@/lib/hooks/use-can-write", () => ({ useCanWrite: () => access }));
const openApiFile = vi.hoisted(() => vi.fn(async () => ({ ok: true })));
vi.mock("@/lib/bookkeeping/api-file", () => ({ openApiFile }));

const NOW = new Date(2026, 10, 12, 12);
const day = (offset: number) =>
  formatDateISO(new Date(2026, 10, 12 + offset, 12));
const deadline = (id: string, values: Partial<Deadline> = {}) =>
  ({
    id,
    title: `Datum ${id}`,
    due_date: day(3),
    due_time: null,
    deadline_type: "other",
    tax_deadline_type: null,
    source: "user",
    status: "upcoming",
    is_completed: false,
    ...values,
  }) as Deadline;
const tax = (id: string, type: Deadline["tax_deadline_type"], due = day(5)) =>
  deadline(id, {
    deadline_type: "tax",
    tax_deadline_type: type,
    source: "system",
    due_date: due,
  });

const onDeadlineToggle = vi.fn(async () => {});
const onDeadlineEdit = vi.fn();
const list = (deadlines: Deadline[]) =>
  render(
    <IntlProvider locale="sv" messages={sv}>
      <DeadlineList
        deadlines={deadlines}
        onDeadlineToggle={onDeadlineToggle}
        onDeadlineEdit={onDeadlineEdit}
      />
    </IntlProvider>,
  );
const section = (name: string) =>
  within(
    screen.getByRole("heading", { name }).closest("section") as HTMLElement,
  );
const press = (element: HTMLElement) =>
  act(async () => {
    fireEvent.click(element);
  });

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"], now: NOW });
  access.canWrite = true;
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.useRealTimers();
});

describe("DeadlineList", () => {
  it("answers no deadlines with one sentence and no toolbar", () => {
    list([]);
    expect(screen.getByText("Inga deadlines ännu.")).toBeTruthy();
    expect(screen.queryByText("Fakturering")).toBeNull();
  });

  it("puts each deadline under its section with its relative date, time and customer", () => {
    list([
      deadline("a", { due_date: day(-2) }),
      deadline("b", {
        due_date: day(0),
        due_time: "14:30:00",
        customer: { name: "Kund AB" } as Deadline["customer"],
      }),
      deadline("c", { due_date: day(1) }),
      deadline("d", { due_date: day(14) }),
      deadline("e", { due_date: day(15) }),
    ]);
    const text = (name: string) =>
      screen.getByText(name).closest("p")?.textContent;
    expect(section("Förfallna").getByText("Datum a")).toBeTruthy();
    expect(text("Datum a")).toBe("10 nov · Datum a · 2 dagar sedan");
    expect(section("Idag").getByText("Datum b")).toBeTruthy();
    expect(text("Datum b")).toBe(
      "12 nov · Datum b · Idag · kl 14:30 · Kund AB",
    );
    expect(section("Kommande").getByText("Datum c")).toBeTruthy();
    expect(text("Datum c")).toBe("13 nov · Datum c · Imorgon");
    expect(text("Datum d")).toBe("26 nov · Datum d · Om 14 dagar");
    expect(text("Datum e")).toBe("27 nov · Datum e");
  });

  it("collapses the skattekonto obligations of one date into one row, each with its own Markera klar", async () => {
    const agi = tax("agi", "arbetsgivardeklaration");
    list([
      tax("moms", "moms_monthly"),
      deadline("mellan", { due_date: day(5) }),
      agi,
      tax("ensam", "f_skatt", day(9)),
      tax("ink2", "inkomstdeklaration_ab"),
    ]);
    expect(screen.getAllByText("Skattekonto")).toHaveLength(1);
    expect(screen.getByText("2 deadlines samma dag")).toBeTruthy();
    const titles = screen
      .getAllByText(/^Datum /)
      .map((node) => node.textContent);
    expect(titles).toEqual([
      "Datum moms",
      "Datum agi",
      "Datum mellan",
      "Datum ensam",
      "Datum ink2",
    ]);
    const row = screen.getByText("Datum agi").parentElement as HTMLElement;
    await press(within(row).getByRole("button", { name: "Markera klar" }));
    expect(onDeadlineEdit).not.toHaveBeenCalled();
    expect(screen.getByText("Markera som klar?")).toBeTruthy();
    expect(screen.getByText("17 nov · Datum agi")).toBeTruthy();
    expect(onDeadlineToggle).not.toHaveBeenCalled();
    await press(screen.getByRole("button", { name: "Bekräfta" }));
    expect(onDeadlineToggle).toHaveBeenCalledWith(agi);
  });

  it("filters by type, and shows everything again from an empty filter", async () => {
    list([deadline("egen"), tax("moms", "moms_monthly")]);
    await press(screen.getByText("Skatt"));
    expect(screen.queryByText("Datum egen")).toBeNull();
    expect(screen.getByText("Datum moms")).toBeTruthy();
    await press(screen.getByText("Egna"));
    expect(screen.getByText("Datum egen")).toBeTruthy();
    expect(screen.queryByText("Datum moms")).toBeNull();
    await press(screen.getByText("Fakturering"));
    expect(screen.getByText(/Inga deadlines matchar filtret/)).toBeTruthy();
    await press(screen.getByRole("button", { name: "Visa alla" }));
    expect(screen.getByText("Datum egen")).toBeTruthy();
    expect(screen.getByText("Datum moms")).toBeTruthy();
  });

  it("folds the done ones, and undoes one without asking", async () => {
    const done = deadline("klar", { is_completed: true, due_date: day(-9) });
    list([done]);
    expect(screen.queryByText("Datum klar")).toBeNull();
    await press(screen.getByRole("button", { name: "Visa klara (1)" }));
    expect(section("Klara").getByText("Datum klar")).toBeTruthy();
    expect(screen.queryByText(/dagar sedan/)).toBeNull();
    await press(screen.getByRole("button", { name: "Ångra klar" }));
    expect(onDeadlineToggle).toHaveBeenCalledWith(done);
    expect(screen.queryByText("Markera som klar?")).toBeNull();
    await press(screen.getByRole("button", { name: "Dölj klara" }));
    expect(screen.queryByText("Datum klar")).toBeNull();
  });

  it("opens the edit dialog from the row, and the source document beside it", async () => {
    const own = deadline("brev", {
      source_document_id: "doc-1",
      source_document: {
        file_name: "besked.pdf",
      } as Deadline["source_document"],
    });
    list([own]);
    await press(screen.getByRole("button", { name: "Källa: besked.pdf" }));
    expect(openApiFile).toHaveBeenCalledWith("/documents/doc-1/inline", {
      newTab: true,
    });
    expect(onDeadlineEdit).not.toHaveBeenCalled();
    await press(screen.getByText("Datum brev"));
    expect(onDeadlineEdit).toHaveBeenCalledWith(own);
  });

  it("carries Bolagsverket's mark on company-law dates only, and locks a viewer out", () => {
    access.canWrite = false;
    list([
      deadline("stamma", { tax_deadline_type: "arsstamma" }),
      tax("moms", "moms_monthly"),
    ]);
    expect(
      screen.getAllByRole("img").map((i) => i.getAttribute("alt")),
    ).toEqual(["Bolagsverket"]);
    for (const button of screen.getAllByRole("button", {
      name: "Markera klar",
    }))
      expect((button as HTMLButtonElement).disabled).toBe(true);
  });
});
