// @vitest-environment jsdom
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { type ReactElement, useState } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  type InvoiceAttachmentFile,
  InvoiceAttachmentsSection,
} from "@/components/invoices/InvoiceAttachmentsSection";
import { InvoiceUnderlagSection } from "@/components/invoices/InvoiceUnderlagSection";
import QuotePartDialog from "@/components/invoices/QuotePartDialog";
import type { ArkivDocumentRow } from "@/lib/arkiv/document-row";
import sv from "@/messages/sv.json";

/**
 * Fortknox-only cases (Accounted had no test that renders these): what "Bilagor", "Underlag", the archive picker and
 * "Skapa delfaktura" ask the API for, and what they refuse before asking.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({
  apiFetch,
  apiFetcher: apiFetch,
}));
const toast = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));
const push = vi.hoisted(() => vi.fn());
vi.mock("@/lib/navigation/app-router", () => ({
  useAppRouter: () => ({ push }),
}));
const tab = vi.hoisted(() => ({
  blocked: false,
  navigate: vi.fn(() => true),
  close: vi.fn(),
}));
vi.mock("@/lib/browser/deferred-tab", () => ({ openDeferredTab: () => tab }));
vi.mock("@/components/bookkeeping/DocumentViewerPane", () => ({
  default: () => null,
}));

const att = sv.invoice_attachments;
const und = sv.invoice_underlag;
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });

type Handler = (init?: { body?: unknown }) => Response;
let routes: Record<string, Handler>;
const calls = (key: string) =>
  apiFetch.mock.calls.filter(
    ([path, init]) => `${init?.method ?? "GET"} ${path}` === key,
  );
const bodies = (key: string) =>
  calls(key).map(([, init]) => JSON.parse(init.body));

beforeEach(() => {
  routes = {};
  tab.blocked = false;
  apiFetch.mockImplementation(
    async (path: string, init?: { method?: string }) => {
      const handler = routes[`${init?.method ?? "GET"} ${path}`];
      if (!handler)
        throw new Error(`unexpected ${init?.method ?? "GET"} ${path}`);
      return handler(init as { body?: unknown });
    },
  );
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const show = (ui: ReactElement) =>
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      {ui}
    </IntlProvider>,
  );
const button = (name: string | RegExp) => screen.getByRole("button", { name });
const file = (name: string, type: string) => new File(["x"], name, { type });
const pickFiles = (files: File[]) =>
  fireEvent.change(
    document.querySelector('input[type="file"]') as HTMLInputElement,
    { target: { files } },
  );

const archived = (
  id: string,
  over: Partial<ArkivDocumentRow> = {},
): ArkivDocumentRow => ({
  document_id: id,
  created_at: "2026-10-01T08:00:00Z",
  file_name: `${id}.pdf`,
  mime_type: "application/pdf",
  file_size_bytes: 1024,
  title: `Dokument ${id}`,
  document_date: "2026-10-01",
  doc_type: null,
  page_count: 1,
  counterparty: "Ahlsell",
  amount: null,
  currency: null,
  period: null,
  linked: {
    journal_entry_id: null,
    voucher: null,
    agreement_id: null,
    expected: 0,
    held: false,
    unclassified: false,
    reading: false,
  },
  href: "",
  ...over,
});
const ARCHIVE = "GET /arkiv/documents?limit=100";

describe("InvoiceAttachmentsSection", () => {
  const LIST = "/invoices/inv-1/attachments";
  const stored = (id: string): InvoiceAttachmentFile => ({
    document_id: id,
    file_name: `${id}.pdf`,
    file_size_bytes: 2048,
  });
  const saved = (channel: "email" | "peppol" = "email") => (
    <InvoiceAttachmentsSection
      target={{ kind: "invoice", invoiceId: "inv-1" }}
      channel={channel}
    />
  );

  it("uploads a picked file to the archive, then attaches it to the saved draft", async () => {
    routes[`GET ${LIST}`] = () => json({ data: [stored("d1")] });
    routes["POST /documents"] = () => json({ data: { id: "d2" } });
    routes[`POST ${LIST}`] = () => json({ data: [stored("d1"), stored("d2")] });
    show(saved());
    await screen.findByText("d1.pdf");

    pickFiles([file("tid.pdf", "application/pdf")]);

    await screen.findByText("d2.pdf");
    const form = calls("POST /documents")[0][1].body as FormData;
    expect(form.get("upload_source")).toBe("file_upload");
    expect((form.get("file") as File).name).toBe("tid.pdf");
    expect(bodies(`POST ${LIST}`)).toEqual([{ document_ids: ["d2"] }]);
  });

  it("refuses a file that is no PDF on a Peppol send, before any upload", async () => {
    routes[`GET ${LIST}`] = () => json({ data: [] });
    show(saved("peppol"));
    await waitFor(() =>
      expect(button(att.add)).toHaveProperty("disabled", false),
    );

    pickFiles([file("foto.png", "image/png")]);

    expect(screen.getByRole("alert").textContent).toBe(
      att.peppol_pdf_only.replace("{name}", "foto.png"),
    );
    expect(calls("POST /documents")).toHaveLength(0);
  });

  it("takes a file off the draft, and says the API's refusal when it may not", async () => {
    routes[`GET ${LIST}`] = () => json({ data: [stored("d1")] });
    routes[`DELETE ${LIST}/d1`] = () =>
      json(
        {
          error: {
            code: "INVOICE_ATTACHMENTS_LOCKED",
            message: "Fakturan är redan skickad.",
            message_en: "The invoice has been sent.",
          },
        },
        409,
      );
    show(saved());
    await screen.findByText("d1.pdf");
    const remove = att.remove.replace("{name}", "d1.pdf");

    fireEvent.click(button(remove));
    await screen.findByRole("alert");
    expect(screen.getByText("d1.pdf")).toBeTruthy();

    routes[`DELETE ${LIST}/d1`] = () => json({ data: { removed: true } });
    fireEvent.click(button(remove));
    await waitFor(() => expect(screen.queryByText("d1.pdf")).toBeNull());
  });

  it("holds archive picks for an unsaved document without linking anything", async () => {
    routes[ARCHIVE] = () =>
      json({
        data: [
          archived("d1"),
          archived("d2"),
          archived("d3", { mime_type: "application/zip", file_name: "d3.zip" }),
        ],
      });
    function Staged() {
      const [files, setFiles] = useState([stored("d1")]);
      return (
        <InvoiceAttachmentsSection
          target={{ kind: "staged", files, onChange: setFiles }}
        />
      );
    }
    show(<Staged />);

    fireEvent.click(button(att.add_from_archive));
    await screen.findByText("Dokument d2");
    // Already attached, and a type no send carries: listed, not offered.
    expect(screen.getByText(att.picker_attached)).toBeTruthy();
    expect(screen.getByText(att.picker_unsupported)).toBeTruthy();
    const boxes = screen.getAllByRole("checkbox") as HTMLButtonElement[];
    expect(boxes.map((box) => box.disabled)).toEqual([true, false, true]);

    fireEvent.click(boxes[1]);
    fireEvent.click(button("Bifoga 1 fil"));

    await screen.findByText("d2.pdf");
    expect(apiFetch).toHaveBeenCalledTimes(1);
  });
});

describe("InvoiceArchivePicker", () => {
  const open = async () => {
    routes["GET /invoices/inv-1/attachments"] = () => json({ data: [] });
    show(
      <InvoiceAttachmentsSection
        target={{ kind: "invoice", invoiceId: "inv-1" }}
      />,
    );
    await waitFor(() =>
      expect(button(att.add_from_archive)).toHaveProperty("disabled", false),
    );
    fireEvent.click(button(att.add_from_archive));
  };

  it("says the archive could not be read, and reads it again on request", async () => {
    routes[ARCHIVE] = () => json({}, 500);
    await open();
    const retry = await screen.findByRole("button", { name: /Försök igen/ });
    expect(screen.queryByText(att.picker_empty)).toBeNull();

    routes[ARCHIVE] = () => json({ data: [archived("d1")] });
    fireEvent.click(retry);
    await screen.findByText("Dokument d1");
  });

  it("narrows the loaded rows on one character and asks the server from two", async () => {
    routes[ARCHIVE] = () =>
      json({ data: [archived("d1"), archived("d2", { title: "Zinkrör" })] });
    routes["GET /arkiv/documents?limit=100&q=zi"] = () =>
      json({ data: [archived("d9", { title: "Zink på sida två" })] });
    await open();
    await screen.findByText("Dokument d1");
    const search = screen.getByLabelText(att.picker_search_placeholder);

    fireEvent.change(search, { target: { value: "z" } });
    expect(screen.queryByText("Dokument d1")).toBeNull();
    expect(screen.getByText("Zinkrör")).toBeTruthy();

    fireEvent.change(search, { target: { value: "zi" } });
    await screen.findByText("Zink på sida två");
  });

  it("refuses a pick that takes the files past the total limit", async () => {
    const big = { file_size_bytes: 9 * 1024 * 1024 };
    routes[ARCHIVE] = () =>
      json({ data: ["d1", "d2", "d3"].map((id) => archived(id, big)) });
    await open();
    await screen.findByText("Dokument d1");
    for (const box of screen.getAllByRole("checkbox")) fireEvent.click(box);
    expect(screen.getByRole("alert").textContent).toBe(att.total_too_large);
    expect(button("Bifoga 2 filer")).toBeTruthy();
  });
});

describe("InvoiceUnderlagSection", () => {
  const LIST = "/invoices/inv-1/underlag";
  const row = (id: string, voucher: string | null = null) => ({
    document_id: id,
    file_name: `${id}.pdf`,
    mime_type: "application/pdf",
    file_size_bytes: 2048,
    journal_entry_id: null,
    voucher,
    document_created_at: null,
    attached_at: "2026-10-01T08:00:00Z",
  });
  const answer = (...rows: ReturnType<typeof row>[]) =>
    json({ data: { underlag: rows } });

  it("lists the documents, and offers no change to a reader", async () => {
    routes[`GET ${LIST}`] = () => answer(row("d1", "A12"));
    show(<InvoiceUnderlagSection invoiceId="inv-1" canWrite={false} />);
    await screen.findByText("d1.pdf");
    expect(screen.getByText("På A12")).toBeTruthy();
    expect(screen.queryByRole("button", { name: und.upload })).toBeNull();
    expect(
      screen.queryByRole("button", {
        name: und.remove.replace("{name}", "d1.pdf"),
      }),
    ).toBeNull();
  });

  it("uploads a file reusing a stored copy of the same bytes, and links it", async () => {
    routes[`GET ${LIST}`] = () => answer();
    routes["POST /documents"] = () => json({ data: { id: "d1" } });
    routes[`POST ${LIST}`] = () => answer(row("d1"));
    show(<InvoiceUnderlagSection invoiceId="inv-1" canWrite />);
    await screen.findByText(und.empty);

    pickFiles([file("grossist.pdf", "application/pdf")]);

    await screen.findByText("d1.pdf");
    const form = calls("POST /documents")[0][1].body as FormData;
    expect(form.get("dedupe_by_content")).toBe("true");
    expect(bodies(`POST ${LIST}`)).toEqual([{ document_ids: ["d1"] }]);
  });

  it("links a pick of more than 25 archived documents in turns, whatever their type", async () => {
    const ids = Array.from({ length: 27 }, (_, i) => `d${i}`);
    routes[`GET ${LIST}`] = () => answer();
    routes[ARCHIVE] = () =>
      json({
        data: ids.map((id) => archived(id, { mime_type: "application/zip" })),
      });
    routes[`POST ${LIST}`] = () => answer(row("d0"));
    show(<InvoiceUnderlagSection invoiceId="inv-1" canWrite />);
    await screen.findByText(und.empty);
    fireEvent.click(button(und.choose_from_archive));
    await screen.findByText("Dokument d0");
    for (const box of screen.getAllByRole("checkbox")) fireEvent.click(box);
    fireEvent.click(button("Lägg till 27 dokument"));

    await waitFor(() => expect(bodies(`POST ${LIST}`)).toHaveLength(2));
    expect(bodies(`POST ${LIST}`)).toEqual([
      { document_ids: ids.slice(0, 25) },
      { document_ids: ids.slice(25) },
    ]);
  });

  it("opens a document in a new tab, and says so when the tab is blocked or the file refused", async () => {
    vi.stubGlobal(
      "URL",
      Object.assign(URL, {
        createObjectURL: () => "blob:d1",
        revokeObjectURL: vi.fn(),
      }),
    );
    routes[`GET ${LIST}`] = () => answer(row("d1"));
    routes["GET /documents/d1/inline"] = () => new Response("pdf");
    show(<InvoiceUnderlagSection invoiceId="inv-1" canWrite />);
    const name = await screen.findByText("d1.pdf");

    fireEvent.click(name);
    await waitFor(() => expect(tab.navigate).toHaveBeenCalledWith("blob:d1"));

    routes["GET /documents/d1/inline"] = () => json({}, 404);
    fireEvent.click(name);
    await screen.findByRole("alert");
    expect(tab.close).toHaveBeenCalled();

    tab.blocked = true;
    fireEvent.click(name);
    expect(screen.getByRole("alert").textContent).toBe(und.open_blocked);
    vi.unstubAllGlobals();
  });
});

describe("QuotePartDialog", () => {
  const t = sv.invoice_detail;
  const onOpenChange = vi.fn();
  const dialog = () =>
    show(
      <QuotePartDialog
        quote={{
          id: "q-1",
          invoice_number: "OFF-7",
          subtotal: 25000,
          currency: "SEK",
        }}
        conversions={[{ status: "sent", subtotal: 12500 }]}
        open
        onOpenChange={onOpenChange}
      />,
    );
  const type = (value: string) =>
    fireEvent.change(screen.getByRole("textbox"), { target: { value } });
  const createButton = () => button(t.quote_create_part) as HTMLButtonElement;

  it("creates an invoice for a percent of the quote and opens it", async () => {
    routes["POST /invoices/q-1/convert"] = () =>
      json({ data: { id: "inv-9", invoice_number: "1042" } });
    dialog();
    expect(createButton().disabled).toBe(true);
    type("20");
    fireEvent.click(createButton());
    await waitFor(() => expect(push).toHaveBeenCalledWith("/invoices/inv-9"));
    expect(bodies("POST /invoices/q-1/convert")).toEqual([{ percent: 20 }]);
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it("sends a net amount in the amount mode, and never more than remains", async () => {
    routes["POST /invoices/q-1/convert"] = () =>
      json(
        {
          error: {
            code: "INVOICE_QUOTE_PART_OUT_OF_RANGE",
            message: "Delen är större än det som återstår.",
            message_en: "x",
          },
        },
        400,
      );
    dialog();
    type("60");
    expect(createButton().disabled).toBe(true);

    fireEvent.click(screen.getByText(t.quote_part_mode_amount));
    type("12 500,50");
    expect(createButton().disabled).toBe(true);
    type("5 000,50");
    fireEvent.click(createButton());

    await waitFor(() => expect(toast).toHaveBeenCalled());
    expect(bodies("POST /invoices/q-1/convert")).toEqual([{ amount: 5000.5 }]);
    expect(toast.mock.calls[0][0]).toMatchObject({
      title: t.convert_failed_title,
      variant: "destructive",
    });
    expect(push).not.toHaveBeenCalled();
  });
});
