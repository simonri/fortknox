// @vitest-environment jsdom
// Fortknox: Accounted tests the editor's model (disclosures/editor-model.test.ts), not the component. These cover which
// inputs a requirement shows, that a save sends only what changed, and the viewer's lock.
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ComponentProps } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { DisclosureEvaluation } from "@/lib/bokslut/arsredovisning/disclosures/types";
import type { EquitySpecificationYear } from "@/lib/bokslut/arsredovisning/equity-specification";
import sv from "@/messages/sv.json";
import { K3DisclosureEditor } from "./K3DisclosureEditor";

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const toast = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));
const state = vi.hoisted(() => ({ canWrite: true }));
vi.mock("@/lib/hooks/use-can-write", () => ({
  useCanWrite: () => ({ canWrite: state.canWrite }),
}));

const strings = sv.k3Disclosures;

const requirement = (
  over: Partial<DisclosureEvaluation>,
): DisclosureEvaluation => ({
  id: "risks",
  code: "AR-K3-RISKS",
  title: "Risker",
  concept: null,
  sources: ["ÅRL 6:1", "K3 3.7"],
  placement: "management_report",
  producer: "typed",
  applicability: "applies",
  status: "missing",
  content: null,
  message: null,
  question: null,
  text_label: null,
  confirmation: null,
  choices: [],
  hint: null,
  existing: null,
  ...over,
});

const EQUITY: EquitySpecificationYear = {
  fiscal_period_id: "p1",
  name: "2025",
  period_start: "2025-01-01",
  period_end: "2025-12-31",
  posts: [],
  totals: { opening: 0, movements: {}, closing: 0 },
  derived: false,
  unclassified: [
    {
      journal_entry_id: "e1",
      voucher: "A12",
      entry_date: "2025-05-02",
      description: "Tillskott",
      amount: 50000,
      concepts: ["BalanseratResultat"],
    },
  ],
};

const onSaved = vi.fn();
const onDirtyChange = vi.fn();
const mount = (over: Partial<ComponentProps<typeof K3DisclosureEditor>> = {}) =>
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <K3DisclosureEditor
        periodId="p1"
        evaluations={[requirement({})]}
        answers={{}}
        equityYear={null}
        equityOverrides={{}}
        equityStatementSeparate={false}
        onSaved={onSaved}
        onDirtyChange={onDirtyChange}
        {...over}
      />
    </IntlProvider>,
  );
const saveButton = () =>
  screen.getByRole("button", { name: strings.save }) as HTMLButtonElement;
const sent = () => JSON.parse(apiFetch.mock.calls[0][1].body);
const pick = async (trigger: HTMLElement, option: string) => {
  fireEvent.keyDown(trigger, { key: "Enter" });
  fireEvent.keyDown(await screen.findByRole("option", { name: option }), {
    key: "Enter",
  });
};

beforeEach(() => {
  state.canWrite = true;
  Element.prototype.scrollIntoView = vi.fn();
  apiFetch.mockResolvedValue(
    new Response(JSON.stringify({ data: { updated_at: "2026-01-02" } })),
  );
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("K3DisclosureEditor", () => {
  it("saves only the answer that changed", async () => {
    mount({
      evaluations: [
        requirement({}),
        requirement({
          id: "future",
          title: "Framtid",
          text_label: "Utveckling",
        }),
      ],
      answers: { future: { text: "Oförändrad" } },
    });
    expect(screen.getAllByText(strings.status_missing)).toHaveLength(2);
    expect(saveButton().disabled).toBe(true);
    fireEvent.change(screen.getByLabelText(strings.text_label), {
      target: { value: "Valutarisk" },
    });
    expect(onDirtyChange).toHaveBeenLastCalledWith(true);
    fireEvent.click(saveButton());
    await waitFor(() => expect(onSaved).toHaveBeenCalledWith("2026-01-02"));
    expect(apiFetch.mock.calls[0][0]).toBe(
      "/bookkeeping/fiscal-periods/p1/arsredovisning/narrative",
    );
    expect(sent()).toEqual({
      disclosure_answers: { risks: { text: "Valutarisk" } },
    });
    expect(toast).toHaveBeenCalledWith({ title: strings.saved });
  });

  it("asks whether a requirement applies before it asks for its content", async () => {
    mount({
      evaluations: [
        requirement({
          applicability: "ask",
          producer: "confirmed",
          question: "Finns det?",
          confirmation: "Jag bekräftar",
        }),
      ],
    });
    expect(screen.queryByText("Jag bekräftar")).toBeNull();
    await pick(screen.getByLabelText("Finns det?"), strings.yes);
    fireEvent.click(await screen.findByLabelText("Jag bekräftar"));
    fireEvent.click(saveButton());
    await waitFor(() => expect(apiFetch).toHaveBeenCalled());
    expect(sent()).toEqual({
      disclosure_answers: { risks: { applies: true, confirmed: true } },
    });
  });

  it("classifies an equity verifikat and moves the specification to its own statement", async () => {
    mount({ evaluations: [], equityYear: EQUITY });
    expect(screen.getByText(strings.nothing_to_answer)).toBeTruthy();
    await pick(
      screen.getByLabelText(strings.equity_kind_label),
      "Erhållna tillskott",
    );
    fireEvent.click(screen.getByLabelText(strings.equity_separate));
    fireEvent.click(saveButton());
    await waitFor(() => expect(apiFetch).toHaveBeenCalled());
    expect(sent()).toEqual({
      equity_movement_overrides: { e1: "aktieagartillskott" },
      equity_statement_separate: true,
    });
  });

  it("lists an unsupported requirement and keeps the draft when the save is refused", async () => {
    apiFetch.mockResolvedValue(
      new Response(
        JSON.stringify({ error: { code: "X", message: "Året är låst" } }),
        { status: 409 },
      ),
    );
    mount({
      evaluations: [
        requirement({}),
        requirement({
          id: "first",
          status: "unsupported",
          applicability: "not_applicable",
          message: "Första K3-året stöds inte",
        }),
      ],
    });
    expect(screen.getByText("Första K3-året stöds inte")).toBeTruthy();
    const text = screen.getByLabelText(
      strings.text_label,
    ) as HTMLTextAreaElement;
    fireEvent.change(text, { target: { value: "Valutarisk" } });
    fireEvent.click(saveButton());
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        expect.objectContaining({
          title: strings.save_error,
          variant: "destructive",
        }),
      ),
    );
    expect(onSaved).not.toHaveBeenCalled();
    expect(text.value).toBe("Valutarisk");
  });

  it("does not let a viewer save", () => {
    state.canWrite = false;
    mount();
    fireEvent.change(screen.getByLabelText(strings.text_label), {
      target: { value: "Valutarisk" },
    });
    expect(saveButton().disabled).toBe(true);
    expect(saveButton().title).toBe(sv.common.viewer_disabled_tooltip);
  });
});
