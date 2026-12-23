// @vitest-environment jsdom
import { TooltipProvider } from "@fortknox/ui/components/tooltip";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { type ReactNode, useState } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { VoucherWarning } from "@/lib/bookkeeping/voucher-plausibility";
import en from "@/messages/en.json";
import sv from "@/messages/sv.json";
import VoucherWarningsDialog from "./VoucherWarningsDialog";
import { WithCorrection } from "./WithCorrection";

/** Fortknox-only cases: Accounted has no tests of these two components. */

const api = vi.hoisted(() => ({ calls: [] as string[] }));
vi.mock("@/lib/extensions/api-fetch", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  apiFetch: async (path: string) => {
    api.calls.push(path);
    return new Response(
      JSON.stringify({ data: { id: "entry-1", status: "posted" } }),
    );
  },
}));
vi.mock("./CorrectionEntryDialog", () => ({
  default: ({
    open,
    entry,
    onCorrected,
  }: {
    open: boolean;
    entry: { id: string };
    onCorrected: () => void;
  }) =>
    open ? (
      <button type="button" onClick={onCorrected}>
        rätta {entry.id}
      </button>
    ) : null,
}));

function show(node: ReactNode, locale: "sv" | "en" = "sv") {
  return render(
    <IntlProvider
      locale={locale}
      messages={locale === "sv" ? sv : en}
      timeZone="Europe/Stockholm"
    >
      <TooltipProvider>{node}</TooltipProvider>
    </IntlProvider>,
  );
}

beforeEach(() => {
  api.calls.length = 0;
});
afterEach(cleanup);

describe("WithCorrection", () => {
  function Menu({
    entryId,
    onCorrected,
  }: {
    entryId: string | null;
    onCorrected?: () => void;
  }) {
    const [menuOpen, setMenuOpen] = useState(true);
    return (
      <WithCorrection journalEntryId={entryId} onCorrected={onCorrected}>
        {(correction) =>
          menuOpen ? (
            <button
              type="button"
              onClick={() => {
                correction?.open();
                setMenuOpen(false);
              }}
            >
              {correction ? "Skapa ändringsverifikation" : "Ingen verifikation"}
            </button>
          ) : null
        }
      </WithCorrection>
    );
  }

  it("opens the correction dialog after the menu item that asked for it is gone", async () => {
    const onCorrected = vi.fn();
    show(<Menu entryId="entry-1" onCorrected={onCorrected} />);
    fireEvent.click(
      screen.getByRole("button", { name: "Skapa ändringsverifikation" }),
    );
    fireEvent.click(await screen.findByRole("button", { name: /entry-1/ }));
    expect(
      screen.queryByRole("button", { name: "Skapa ändringsverifikation" }),
    ).toBeNull();
    expect(api.calls).toEqual(["/bookkeeping/journal-entries/entry-1"]);
    expect(onCorrected).toHaveBeenCalledOnce();
  });

  it("passes null through when there is no voucher to correct", () => {
    show(<Menu entryId={null} />);
    expect(
      screen.getByRole("button", { name: "Ingen verifikation" }),
    ).toBeTruthy();
  });
});

describe("VoucherWarningsDialog", () => {
  const warnings = [
    {
      code: "DUPLICATE",
      message_sv: "Finns redan",
      message_en: "Already booked",
      details: { journal_entry_id: "entry-9" },
    },
    {
      code: "OTHER",
      message_sv: "Ovanligt",
      message_en: "Unusual",
      details: {},
    },
  ] as unknown as VoucherWarning[];
  const handlers = () => ({ onCancel: vi.fn(), onConfirm: vi.fn() });

  it("stays closed without warnings", () => {
    show(
      <VoucherWarningsDialog
        warnings={null}
        processing={false}
        {...handlers()}
      />,
    );
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("lists the warnings, links the voucher one names, and answers both ways", () => {
    const h = handlers();
    show(
      <VoucherWarningsDialog warnings={warnings} processing={false} {...h} />,
    );
    expect(screen.getByText("Finns redan")).toBeTruthy();
    expect(screen.getByText("Ovanligt")).toBeTruthy();
    const links = screen.getAllByRole("link", { name: "Visa verifikationen" });
    expect(links.map((a) => a.getAttribute("href"))).toEqual([
      "/bookkeeping/entry-9",
    ]);
    fireEvent.click(screen.getByRole("button", { name: "Bokför ändå" }));
    expect(h.onConfirm).toHaveBeenCalledOnce();
    fireEvent.click(
      screen.getByRole("button", { name: "Rätta verifikationen" }),
    );
    expect(h.onCancel).toHaveBeenCalledOnce();
  });

  it("speaks English, with the caller's intro and way back", () => {
    show(
      <VoucherWarningsDialog
        warnings={warnings}
        processing={false}
        intro="About 2 rows"
        cancelLabel="Back"
        {...handlers()}
      />,
      "en",
    );
    expect(screen.getByText("Already booked")).toBeTruthy();
    expect(screen.getByText("About 2 rows")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Back" })).toBeTruthy();
  });
});
