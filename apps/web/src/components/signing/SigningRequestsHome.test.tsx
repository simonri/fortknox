// @vitest-environment jsdom
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import type { ComponentProps, ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SIGNING_MAX_DOCUMENT_BYTES } from "@/lib/signing/types";
import sv from "@/messages/sv.json";
import { SigningRequestsHome } from "./SigningRequestsHome";

/** corporate.web.04 (no Accounted test renders this page): who is offered the upload, the refusals before and after it, the dialog it opens, and what a dialog closed without sending leaves behind. */

const availability = vi.hoisted(() => ({
  value: { offered: true, available: true, arsredovisning: false, known: true },
}));
vi.mock("./use-signing-availability", () => ({
  useSigningAvailability: () => availability.value,
}));
const lock = vi.hoisted(() => ({
  value: { canWrite: true, lockedTitle: undefined as string | undefined },
}));
vi.mock("@/components/ui/viewer-lock", () => ({
  useViewerLock: () => lock.value,
}));
const uploadToArchive = vi.hoisted(() => vi.fn());
vi.mock("@/lib/documents/archive-upload", async (original) => ({
  ...(await original<object>()),
  uploadToArchive,
}));
vi.mock("@tanstack/react-router", () => ({
  Link: ({ to, ...props }: ComponentProps<"a"> & { to: string }) => (
    <a href={to} {...props} />
  ),
  useRouter: () => ({}),
}));
vi.mock("./SigningRequestsList", () => ({
  SigningRequestsList: (p: {
    reloadSignal: number;
    notice: ReactNode;
    emptyOffer?: { description: string; action: ReactNode };
  }) => (
    <div>
      <div data-testid="reload">{p.reloadSignal}</div>
      <div data-testid="notice">{p.notice}</div>
      <div data-testid="empty">{p.emptyOffer?.description}</div>
    </div>
  ),
}));
vi.mock("./RequestSignatureDialog", () => ({
  RequestSignatureDialog: (p: {
    documentId: string;
    fileName: string;
    onOpenChange: (open: boolean) => void;
    onCreated: () => void;
  }) => (
    <div role="dialog">
      {`${p.documentId} ${p.fileName}`}
      <button type="button" onClick={p.onCreated}>
        send
      </button>
      <button type="button" onClick={() => p.onOpenChange(false)}>
        close
      </button>
    </div>
  ),
}));

const t = sv.signing;
const pdf = (size?: number) => {
  const file = new File(["%PDF"], "avtal.pdf", { type: "application/pdf" });
  if (size !== undefined) Object.defineProperty(file, "size", { value: size });
  return file;
};
const show = () =>
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <SigningRequestsHome />
    </IntlProvider>,
  );
const input = () =>
  document.querySelector('input[type="file"]') as HTMLInputElement;
const choose = async (file: File) => {
  await act(async () => {
    fireEvent.change(input(), { target: { files: [file] } });
  });
};
const click = async (name: string) => {
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name }));
  });
};
const notice = () => screen.getByTestId("notice").textContent;
const upload = () =>
  screen.queryByRole("button", { name: t.upload_for_signing });

beforeEach(() => {
  availability.value = {
    offered: true,
    available: true,
    arsredovisning: false,
    known: true,
  };
  lock.value = { canWrite: true, lockedTitle: undefined };
  uploadToArchive.mockResolvedValue({
    ok: true,
    documentId: "d1",
    deduplicated: false,
  });
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("SigningRequestsHome", () => {
  it("offers no upload where signing is not in the plan", () => {
    availability.value = { ...availability.value, available: false };
    show();
    expect(upload()).toBeNull();
    expect(screen.getByTestId("empty").textContent).toBe("");
  });

  it("locks the upload for a read-only member and does not offer it again below", () => {
    lock.value = { canWrite: false, lockedTitle: "Bara läsning" };
    show();
    expect((upload() as HTMLButtonElement).disabled).toBe(true);
    expect(upload()?.title).toBe("Bara läsning");
    expect(screen.getByTestId("empty").textContent).toBe("");
  });

  it("opens the picker for PDFs only", async () => {
    show();
    const opened = vi.spyOn(input(), "click").mockImplementation(() => {});
    await click(t.upload_for_signing);
    expect(opened).toHaveBeenCalledTimes(1);
    expect(input().accept).toBe(".pdf,application/pdf");
    expect(screen.getByTestId("empty").textContent).toBe(
      t.list_empty_upload_body,
    );
  });

  it("refuses what cannot be signed before anything is uploaded", async () => {
    show();
    await choose(new File(["x"], "kvitto.jpg", { type: "image/jpeg" }));
    expect(notice()).toContain("kvitto.jpg är inte en PDF.");
    await choose(pdf(SIGNING_MAX_DOCUMENT_BYTES + 1024 * 1024));
    expect(notice()).toMatch(
      /avtal\.pdf är 11\D.*gränsen för signering är 10\D/,
    );
    expect(notice()).toContain(t.upload_for_signing_other_file);
    expect(uploadToArchive).not.toHaveBeenCalled();
  });

  it("uploads, says so, and opens Begär signering on the document", async () => {
    let finish: (value: unknown) => void = () => {};
    uploadToArchive.mockReturnValue(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    show();
    await choose(pdf());
    expect(notice()).toBe("Laddar upp avtal.pdf till arkivet…");
    expect((upload() as HTMLButtonElement).disabled).toBe(true);
    await act(async () =>
      finish({ ok: true, documentId: "d1", deduplicated: false }),
    );
    expect(screen.getByRole("dialog").textContent).toContain("d1 avtal.pdf");
    expect(notice()).toBe("");
  });

  it("reads the list again when it was sent, with nothing left to say on closing", async () => {
    show();
    await choose(pdf());
    expect(screen.getByTestId("reload").textContent).toBe("0");
    await click("send");
    expect(screen.getByTestId("reload").textContent).toBe("1");
    await click("close");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(notice()).toBe("");
  });

  it("says where the document is when the dialog closed without sending", async () => {
    show();
    await choose(pdf());
    await click("close");
    expect(notice()).toContain("avtal.pdf ligger i arkivet.");
    expect(
      screen
        .getByRole("link", { name: t.upload_for_signing_open_document })
        .getAttribute("href"),
    ).toBe("/arkiv/dokument/d1");
    expect(screen.getByTestId("reload").textContent).toBe("0");
  });

  it("sends the same file again when nothing answered", async () => {
    uploadToArchive.mockResolvedValueOnce({ ok: false, status: 0, body: null });
    show();
    const file = pdf();
    await choose(file);
    expect(notice()).toContain(
      `avtal.pdf laddades inte upp. ${t.upload_for_signing_no_answer}`,
    );
    await click(sv.common.retry);
    expect(uploadToArchive.mock.calls).toEqual([[file], [file]]);
    expect(screen.getByRole("dialog")).toBeTruthy();
  });

  it("offers another file when the server refused this one", async () => {
    uploadToArchive.mockResolvedValueOnce({
      ok: false,
      status: 400,
      body: { error: { code: "X", message: "Serverns mening." } },
    });
    show();
    await choose(pdf());
    expect(notice()).toContain("avtal.pdf laddades inte upp. Serverns mening.");
    expect(screen.queryByRole("button", { name: sv.common.retry })).toBeNull();
    expect(
      screen.getByRole("button", { name: t.upload_for_signing_other_file }),
    ).toBeTruthy();
  });
});
