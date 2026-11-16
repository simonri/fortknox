// @vitest-environment jsdom
import { Button } from "@fortknox/ui/components/button";
import {
  DestructiveConfirmDialog,
  useDestructiveConfirm,
} from "@fortknox/ui/components/destructive-confirm-dialog";
import { RowStatus } from "@fortknox/ui/components/row-status";
import { SegmentedControl } from "@fortknox/ui/components/segmented-control";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { IntlProvider } from "use-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ConfirmDialog } from "./confirm-dialog";
import { DialogLoadingSkeleton } from "./dialog-loading-skeleton";

// Render checks of the Accounted kit as web_shell.web.02 ported it (no Accounted test covers these files).

afterEach(cleanup);

describe("Button", () => {
  it("shows the spinner and disables itself while loading", () => {
    render(<Button loading>Spara</Button>);
    const button = screen.getByRole("button", { name: "Spara" });
    expect(button).toHaveProperty("disabled", true);
    expect(button.getAttribute("aria-busy")).toBe("true");
    expect(button.getAttribute("data-ph-unmask")).toBe("");
    expect(button.querySelector("svg.animate-spin")).not.toBeNull();
  });

  it("is a pill with the shared toolbar height at size sm", () => {
    render(<Button size="sm">Ny</Button>);
    const button = screen.getByRole("button", { name: "Ny" });
    expect(button.className).toContain("rounded-full");
    expect(button.className).toContain("h-8");
  });

  it("leaves combobox triggers masked in replays", () => {
    render(<Button role="combobox">Kund AB</Button>);
    expect(
      screen.getByRole("combobox").getAttribute("data-ph-unmask"),
    ).toBeNull();
  });
});

describe("RowStatus", () => {
  it("renders a normal state as muted text and an exception as a chip", () => {
    const { rerender } = render(<RowStatus status={{ label: "Bokförd" }} />);
    expect(screen.getByText("Bokförd").tagName).toBe("SPAN");
    rerender(<RowStatus status={{ label: "Utkast", exception: true }} />);
    const chip = screen.getByText("Utkast");
    expect(chip.tagName).toBe("DIV");
    expect(chip.className).toContain("text-attn");
  });
});

describe("SegmentedControl", () => {
  it("does not choose a segment that carries a disabled reason", () => {
    const onChange = vi.fn();
    render(
      <SegmentedControl
        value="a"
        onChange={onChange}
        options={[
          { value: "a", label: "Alla" },
          { value: "b", label: "Öppna", count: 3 },
          { value: "c", label: "Låsta", disabledReason: "Inget att visa" },
        ]}
      />,
    );
    fireEvent.click(screen.getByRole("tab", { name: /Låsta/ }));
    expect(onChange).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("tab", { name: /Öppna/ }));
    expect(onChange).toHaveBeenCalledWith("b");
    expect(screen.getByText("Inget att visa").className).toContain("sr-only");
  });
});

function ConfirmHarness({
  action,
  onResult,
}: {
  action?: () => Promise<void>;
  onResult: (ok: boolean) => void;
}) {
  const { dialogProps, confirm } = useDestructiveConfirm();
  return (
    <>
      <button
        type="button"
        onClick={() =>
          void confirm(
            { title: "Ta bort?", description: "Raden tas bort." },
            action,
          ).then(onResult)
        }
      >
        Öppna
      </button>
      <DestructiveConfirmDialog {...dialogProps} />
    </>
  );
}

describe("useDestructiveConfirm", () => {
  it("resolves true once the action inside the confirm has completed", async () => {
    const onResult = vi.fn();
    const action = vi.fn(async () => {});
    render(<ConfirmHarness action={action} onResult={onResult} />);
    fireEvent.click(screen.getByText("Öppna"));
    fireEvent.click(await screen.findByRole("button", { name: "Bekräfta" }));
    await waitFor(() => expect(onResult).toHaveBeenCalledWith(true));
    expect(action).toHaveBeenCalledOnce();
  });

  it("resolves false when the action throws", async () => {
    const onResult = vi.fn();
    render(
      <ConfirmHarness
        action={async () => {
          throw new Error("nope");
        }}
        onResult={onResult}
      />,
    );
    fireEvent.click(screen.getByText("Öppna"));
    fireEvent.click(await screen.findByRole("button", { name: "Bekräfta" }));
    await waitFor(() => expect(onResult).toHaveBeenCalledWith(false));
  });

  it("resolves false on cancel", async () => {
    const onResult = vi.fn();
    render(<ConfirmHarness onResult={onResult} />);
    fireEvent.click(screen.getByText("Öppna"));
    fireEvent.click(await screen.findByRole("button", { name: "Avbryt" }));
    await waitFor(() => expect(onResult).toHaveBeenCalledWith(false));
  });
});

const messages = { common: { cancel: "Avbryt", loading: "Laddar..." } };

describe("ConfirmDialog", () => {
  it("keeps the dialog open with a pending confirm until onConfirm settles", async () => {
    let settle: () => void = () => {};
    const onOpenChange = vi.fn();
    render(
      <IntlProvider locale="sv" messages={messages}>
        <ConfirmDialog
          open
          onOpenChange={onOpenChange}
          title="Bokför?"
          confirmLabel="Bokför"
          onConfirm={() =>
            new Promise<void>((resolve) => {
              settle = resolve;
            })
          }
        />
      </IntlProvider>,
    );
    expect(screen.getByRole("button", { name: "Avbryt" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Bokför" }));
    await waitFor(() =>
      expect(
        screen
          .getByRole("button", { name: "Bokför" })
          .getAttribute("aria-busy"),
      ).toBe("true"),
    );
    expect(onOpenChange).not.toHaveBeenCalled();
    await act(async () => settle());
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });
});

describe("DialogLoadingSkeleton", () => {
  it("names the dialog with the common loading string", () => {
    render(
      <IntlProvider locale="sv" messages={messages}>
        <DialogLoadingSkeleton />
      </IntlProvider>,
    );
    expect(screen.getByRole("dialog", { name: "Laddar..." })).toBeTruthy();
  });
});
