// @vitest-environment jsdom
/**
 * Fortknox-only cases (Accounted had no test of use-undo-removal.tsx): Ångra puts each item back once, reads the
 * inbox again with the ones that came back, and says in one toast what came back and what was refused.
 */
import { act, cleanup, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";
import { useUndoRemoval } from "./use-undo-removal";

const restoreRemovedItem = vi.hoisted(() => vi.fn());
const toast = vi.hoisted(() => vi.fn());
vi.mock("./removed-items-client", () => ({ restoreRemovedItem }));
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));

function wrapper({ children }: { children: ReactNode }) {
  return (
    <IntlProvider locale="sv" messages={sv} onError={() => {}}>
      {children}
    </IntlProvider>
  );
}

async function undo(ids: string[], onRestored = vi.fn()) {
  const { result } = renderHook(() => useUndoRemoval(onRestored), { wrapper });
  const props = result.current(ids).props as unknown as {
    altText: string;
    onClick: () => void;
  };
  expect(props.altText).toBe("Ångra");
  await act(async () => {
    props.onClick();
    await Promise.resolve();
    await Promise.resolve();
  });
  return onRestored;
}

beforeEach(() => {
  restoreRemovedItem.mockReset();
  toast.mockReset();
});

afterEach(() => {
  cleanup();
});

describe("useUndoRemoval", () => {
  it("puts every item back and says how many came back", async () => {
    restoreRemovedItem.mockResolvedValue({ ok: true });
    const onRestored = await undo(["a", "b"]);
    expect(restoreRemovedItem.mock.calls).toEqual([
      ["a", "sv"],
      ["b", "sv"],
    ]);
    expect(onRestored).toHaveBeenCalledWith(["a", "b"]);
    expect(toast).toHaveBeenCalledWith({
      title: "2 dokument ligger i Inkorgen igen",
    });
  });

  it("says the refusal when nothing came back, without reading the inbox", async () => {
    restoreRemovedItem.mockResolvedValue({
      ok: false,
      message: "Perioden är låst.",
    });
    const onRestored = await undo(["a", "b"]);
    expect(onRestored).not.toHaveBeenCalled();
    expect(toast).toHaveBeenCalledWith({
      title: "Det gick inte att lägga tillbaka",
      description: "Perioden är låst.",
      variant: "destructive",
    });
  });

  it("says both what came back and what was refused", async () => {
    restoreRemovedItem
      .mockResolvedValueOnce({ ok: true })
      .mockResolvedValueOnce({ ok: false, message: "" });
    const onRestored = await undo(["a", "b"]);
    expect(onRestored).toHaveBeenCalledWith(["a"]);
    expect(toast).toHaveBeenCalledWith({
      title: "Dokumentet ligger i Inkorgen igen",
      description: "1 kunde inte läggas tillbaka.",
      variant: "destructive",
    });
  });
});
