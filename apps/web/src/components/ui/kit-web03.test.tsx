// @vitest-environment jsdom
import {
  SlideOver,
  SlideOverBody,
  SlideOverContent,
  SlideOverFooter,
  SlideOverHeader,
} from "@fortknox/ui/components/slide-over";
import { Switch } from "@fortknox/ui/components/switch";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@fortknox/ui/components/table";
import {
  Tabs,
  TabsContent,
  TabsList,
  TabsTrigger,
} from "@fortknox/ui/components/tabs";
import { TagInput } from "@fortknox/ui/components/tag-input";
import { Textarea } from "@fortknox/ui/components/textarea";
import {
  TOOLBAR_FIELD_CLASS,
  TOOLBAR_SEARCH_END_CLASS,
  ToolbarSearch,
} from "@fortknox/ui/components/toolbar-search";
import { reducer, toast, useToast } from "@fortknox/ui/hooks/use-toast";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import { useState } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Toaster } from "./toaster";

// Render checks of the kit files web_shell.web.03 ported (no Accounted test covers them), and the use-toast store.

afterEach(cleanup);

describe("use-toast reducer", () => {
  const t = (id: string) => ({ id, title: id, open: true });

  it("keeps one toast: the newest replaces the last (TOAST_LIMIT 1)", () => {
    const state = reducer(
      { toasts: [t("1")] },
      { type: "ADD_TOAST", toast: t("2") },
    );
    expect(state.toasts.map((x) => x.id)).toEqual(["2"]);
  });

  it("updates the toast with the matching id only", () => {
    const state = reducer(
      { toasts: [t("1")] },
      { type: "UPDATE_TOAST", toast: { id: "1", title: "Sparat" } },
    );
    expect(state.toasts[0].title).toBe("Sparat");
    const untouched = reducer(
      { toasts: [t("1")] },
      { type: "UPDATE_TOAST", toast: { id: "9", title: "Sparat" } },
    );
    expect(untouched.toasts[0].title).toBe("1");
  });

  it("dismissing closes the toast and leaves it in the list", () => {
    const state = reducer(
      { toasts: [t("41")] },
      { type: "DISMISS_TOAST", toastId: "41" },
    );
    expect(state.toasts).toEqual([{ ...t("41"), open: false }]);
  });

  it("removes one toast, or all of them without an id", () => {
    expect(
      reducer(
        { toasts: [t("1"), t("2")] },
        { type: "REMOVE_TOAST", toastId: "1" },
      ).toasts.map((x) => x.id),
    ).toEqual(["2"]);
    expect(
      reducer({ toasts: [t("1"), t("2")] }, { type: "REMOVE_TOAST" }).toasts,
    ).toEqual([]);
  });
});

describe("Toaster", () => {
  it("renders the toast a caller raises, with its variant", () => {
    render(<Toaster />);
    act(() => {
      toast({
        variant: "destructive",
        title: "Kunde inte spara",
        description: "Försök igen.",
      });
    });
    expect(screen.getByText("Kunde inte spara")).toBeTruthy();
    expect(screen.getByText("Försök igen.")).toBeTruthy();
    const root = screen.getByText("Kunde inte spara").closest("li");
    expect(root?.className).toContain("destructive");
  });

  it("renders an error envelope handed over as the title as its message, not as a crash", () => {
    render(<Toaster />);
    act(() => {
      toast({
        title: {
          error: { code: "X", message: "Fakturan är redan skickad" },
        } as never,
      });
    });
    expect(screen.getByText("Fakturan är redan skickad")).toBeTruthy();
  });

  it("shows one toast at a time and hides a dismissed one", () => {
    render(<Toaster />);
    let second: ReturnType<typeof toast> | undefined;
    act(() => {
      toast({ title: "Första" });
      second = toast({ title: "Andra" });
    });
    expect(screen.queryByText("Första")).toBeNull();
    expect(screen.getByText("Andra")).toBeTruthy();
    act(() => second?.dismiss());
    // Closed (open: false in the store), Radix unmounts it.
    expect(screen.queryByText("Andra")).toBeNull();
  });

  it("useToast exposes the same store", () => {
    let seen: number | undefined;
    function Probe() {
      const { toasts } = useToast();
      seen = toasts.length;
      return null;
    }
    render(<Probe />);
    act(() => {
      toast({ title: "Hej" });
    });
    expect(seen).toBe(1);
  });

  it("gives each toast its time on screen unless the caller set one (web_shell.delta.03)", () => {
    let durations: (number | undefined)[] = [];
    function Probe() {
      durations = useToast().toasts.map((t) => t.duration);
      return null;
    }
    render(<Probe />);
    act(() => {
      toast({ title: "Sparat" });
    });
    expect(durations).toEqual([3000]);
    act(() => {
      toast({ variant: "destructive", title: "Fel" });
    });
    expect(durations).toEqual([5000]);
    act(() => {
      toast({ title: "Sparat", duration: 1234 });
    });
    expect(durations).toEqual([1234]);
  });
});

describe("SlideOver", () => {
  it("renders the panel with its header, body and footer when open", () => {
    render(
      <IntlProvider locale="sv" messages={{ common: { close: "Stäng" } }}>
        <SlideOver open>
          <SlideOverContent aria-describedby={undefined}>
            <SlideOverHeader
              kicker="Agent"
              title="Granskning"
              closeLabel="Stäng"
            />
            <SlideOverBody>Innehåll</SlideOverBody>
            <SlideOverFooter>Fot</SlideOverFooter>
          </SlideOverContent>
        </SlideOver>
      </IntlProvider>,
    );
    const dialog = screen.getByRole("dialog");
    expect(dialog.className).toContain("w-[480px]");
    // Stil v3 (web_shell.delta.02): the panel title is 15px/500 in the strong ink, not the display face.
    expect(screen.getByText("Granskning").className).toContain("text-strong");
    expect(screen.getByText("Agent")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Stäng" })).toBeTruthy();
    expect(screen.getByText("Innehåll").className).toContain("overflow-y-auto");
  });
});

describe("Switch", () => {
  it("toggles through Radix and reports the change", () => {
    const onCheckedChange = vi.fn();
    render(<Switch aria-label="Moms" onCheckedChange={onCheckedChange} />);
    const sw = screen.getByRole("switch", { name: "Moms" });
    expect(sw.getAttribute("data-state")).toBe("unchecked");
    fireEvent.click(sw);
    expect(onCheckedChange).toHaveBeenCalledWith(true);
  });
});

describe("Tabs", () => {
  it("shows the active panel and marks its trigger as unmasked chrome", () => {
    render(
      <Tabs defaultValue="a">
        <TabsList>
          <TabsTrigger value="a">Översikt</TabsTrigger>
          <TabsTrigger value="b">Detaljer</TabsTrigger>
        </TabsList>
        <TabsContent value="a">Panel A</TabsContent>
        <TabsContent value="b">Panel B</TabsContent>
      </Tabs>,
    );
    expect(screen.getByText("Panel A")).toBeTruthy();
    expect(screen.queryByText("Panel B")).toBeNull();
    const trigger = screen.getByRole("tab", { name: "Översikt" });
    expect(trigger.getAttribute("data-ph-unmask")).toBe("");
    expect(trigger.getAttribute("data-state")).toBe("active");
  });
});

describe("Table", () => {
  it("wraps the table in a scroll container with Accounted's header style", () => {
    render(
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>Konto</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          <TableRow>
            <TableCell>1930</TableCell>
          </TableRow>
        </TableBody>
      </Table>,
    );
    const table = screen.getByRole("table");
    expect(table.parentElement?.className).toContain("overflow-auto");
    // Stil v3 (web_shell.delta.02): a 12px/500 header in sentence case, never small caps.
    expect(screen.getByText("Konto").className).toContain("text-[12px]");
    expect(screen.getByText("Konto").className).not.toContain("uppercase");
  });
});

describe("Textarea", () => {
  it("forwards its ref and props", () => {
    render(<Textarea placeholder="Anteckning" defaultValue="Hej" />);
    const area = screen.getByPlaceholderText("Anteckning");
    expect((area as HTMLTextAreaElement).value).toBe("Hej");
    expect(area.className).toContain("resize-none");
  });
});

describe("ToolbarSearch", () => {
  it("is a 32px Stil v3 search field with the magnifier inside", () => {
    const { container } = render(<ToolbarSearch placeholder="Sök" />);
    const input = screen.getByPlaceholderText("Sök");
    expect(input.getAttribute("type")).toBe("search");
    expect(input.className).toContain("h-8");
    expect(input.className).toContain("rounded-md");
    expect(input.className).not.toContain("rounded-full");
    expect(input.className).toContain("pl-8");
    // The magnifier lets clicks through to the field under it.
    expect(
      container.querySelector('[aria-hidden="true"].pointer-events-none'),
    ).not.toBeNull();
    // Since Stil v3 the toolbar field class is field-classes.ts's, re-exported.
    expect(TOOLBAR_FIELD_CLASS).toBe("h-8 w-auto");
    expect(TOOLBAR_SEARCH_END_CLASS).toBe(
      "min-w-40 max-w-none flex-1 sm:ml-auto sm:w-60 sm:flex-none",
    );
  });
});

describe("TagInput", () => {
  function Harness({ initial = "" }: { initial?: string }) {
    const [value, setValue] = useState(initial);
    return (
      <>
        <TagInput value={value} onChange={setValue} placeholder="Taggar" />
        <output data-testid="value">{value}</output>
      </>
    );
  }

  it("commits a tag on Enter and on comma", () => {
    render(<Harness />);
    const input = screen.getByPlaceholderText("Taggar");
    fireEvent.change(input, { target: { value: "moms" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(screen.getByTestId("value").textContent).toBe("moms");
    const next = screen.getByRole("textbox");
    fireEvent.change(next, { target: { value: "bank" } });
    fireEvent.keyDown(next, { key: "," });
    expect(screen.getByTestId("value").textContent).toBe("moms, bank");
  });

  it("removes the last tag on Backspace in an empty field", () => {
    render(<Harness initial="moms, bank" />);
    fireEvent.keyDown(screen.getByRole("textbox"), { key: "Backspace" });
    expect(screen.getByTestId("value").textContent).toBe("moms");
  });

  it("splits a pasted comma list into tags", () => {
    render(<Harness initial="moms" />);
    fireEvent.paste(screen.getByRole("textbox"), {
      clipboardData: { getData: () => "bank, lön ,, skatt" },
    });
    expect(screen.getByTestId("value").textContent).toBe(
      "moms, bank, lön, skatt",
    );
  });

  it("commits what was typed on blur", () => {
    render(<Harness />);
    const input = screen.getByPlaceholderText("Taggar");
    fireEvent.change(input, { target: { value: "  kund  " } });
    fireEvent.blur(input);
    expect(screen.getByTestId("value").textContent).toBe("kund");
  });
});
