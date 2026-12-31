// @vitest-environment jsdom
import { QueryClientProvider } from "@tanstack/react-query";
import {
  createMemoryHistory,
  createRootRoute,
  createRouter,
  RouterContextProvider,
} from "@tanstack/react-router";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ArkivQuestion, FieldReviewDocument } from "@/lib/arkiv/questions";
import type { DocumentRecordView } from "@/lib/arkiv/views";
import type { ExtractionView, PipelineView } from "@/lib/documents/views";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import { type DecisionDocument, DocumentDecision } from "./DocumentDecision";
import { DocumentRecord } from "./DocumentRecord";
import { decisionDocumentFor, QuestionCard } from "./QuestionCard";
import { UploadDrop } from "./UploadDrop";

/** The document half of arkiv.web.01, which no Accounted test renders: what each surface asks, sends and says. */

const api = vi.hoisted(() => ({
  answers: {} as Record<string, () => Response>,
  calls: [] as { path: string; body: unknown }[],
}));
vi.mock("@/lib/extensions/api-fetch", () => ({
  apiFetch: async (path: string, init?: { method?: string; body?: string }) => {
    const key = `${init?.method ?? "GET"} ${path}`;
    api.calls.push({ path: key, body: init?.body && JSON.parse(init.body) });
    return api.answers[key]?.() ?? Response.json({ data: null });
  },
}));
const upload = vi.hoisted(() => vi.fn());
vi.mock("@/lib/documents/archive-upload", () => ({ uploadToArchive: upload }));
const toast = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));
const state = vi.hoisted(() => ({ role: "owner" }));
vi.mock("@/contexts/CompanyContext", () => ({
  useCompany: () => ({ role: state.role }),
  useCompanyOptional: () => ({ role: state.role }),
}));
vi.mock("@/components/signing/use-signing-availability", () => ({
  useSigningAvailability: () => ({ available: true, offered: true }),
}));
vi.mock("@/components/signing/SigningRequestsSection", () => ({
  SigningRequestsSection: () => null,
}));
vi.mock("@/components/signing/RequestSignatureDialog", () => ({
  RequestSignatureDialog: () => <i data-testid="sign" />,
}));
vi.mock("@/components/bookkeeping/DocumentViewerPane", () => ({
  default: ({ page }: { page: number | null }) => (
    <i data-testid="viewer">{page}</i>
  ),
}));

const t = sv.arkiv;

async function show(ui: ReactNode) {
  const history = createMemoryHistory({ initialEntries: ["/arkiv"] });
  const router = createRouter({ routeTree: createRootRoute(), history });
  await act(async () => {
    render(
      <QueryClientProvider client={makeQueryClient()}>
        <IntlProvider locale="sv" messages={sv}>
          <RouterContextProvider router={router as never}>
            {ui}
          </RouterContextProvider>
        </IntlProvider>
      </QueryClientProvider>,
    );
  });
  return history;
}

const click = (name: string | RegExp) =>
  fireEvent.click(screen.getByRole("button", { name }));
const writes = () => api.calls.filter((c) => !c.path.startsWith("GET"));
const refusal = () =>
  Response.json({ error: "Dokumentet är redan antaget." }, { status: 409 });

beforeEach(() => {
  api.answers = {};
  api.calls = [];
  state.role = "owner";
  toast.mockReset();
  upload.mockReset();
  Element.prototype.scrollIntoView = vi.fn();
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

const reviewDocument = {
  document_id: "d1",
  file_name: "avi.pdf",
  title: "Hyresavi",
  created_at: "2026-03-01T10:00:00Z",
  page_count: 2,
  doc_type: "other",
  confidence: 0.4,
  relevance: "unsure",
  relevance_reason: "Ställd till någon annan",
  addressed_to: "Anna",
  summary: "En avi",
  suggested_type: "payment receipt",
};
const fieldDocument: FieldReviewDocument = {
  document_id: "d1",
  file_name: "avi.pdf",
  title: "Hyresavi",
  created_at: "2026-03-01T10:00:00Z",
  page_count: 2,
  doc_type: "agreement.rental",
  schema_type: "agreement.rental",
  review_fields: ["monthly_rent", "ends_on"],
  questions: [],
};
const fieldQuestion = (readings: number[]): ArkivQuestion => ({
  id: "field:d1:monthly_rent",
  kind: "field",
  document: fieldDocument,
  field: "monthly_rent",
  check: null,
  readings: readings.map((value, i) => ({ value, page: i + 1, quote: null })),
  remaining: 1,
});
const finding = (
  kind: "settings_mismatch" | "document_expected",
  detail: Record<string, unknown>,
): ArkivQuestion => ({
  id: "f1",
  kind: "finding",
  finding: { finding_id: "f1", kind, subject_id: null, detail },
});

describe("QuestionCard", () => {
  it("admits a held document with one tap, then leaves the list", async () => {
    const answered = vi.fn();
    const question: ArkivQuestion = {
      id: "held:d1",
      kind: "held",
      document: reviewDocument,
    };
    await show(<QuestionCard question={question} onAnswered={answered} />);
    expect(screen.getByText("Hyresavi: rör det här bolaget?")).toBeTruthy();
    expect(screen.getByText("Ställd till någon annan")).toBeTruthy();
    click(t.question_held_yes);
    await waitFor(() => expect(answered).toHaveBeenCalledWith(question));
    expect(writes()).toEqual([
      { path: "POST /documents/d1/admission", body: { decision: "admit" } },
    ]);
    expect(toast).toHaveBeenCalledWith({ title: t.then_admitted });
    expect(screen.queryByText("Hyresavi: rör det här bolaget?")).toBeNull();
  });

  it("says why an answer was refused and keeps the question", async () => {
    api.answers["POST /documents/d1/classification"] = refusal;
    await show(
      <QuestionCard
        question={{
          id: "type:d1",
          kind: "type",
          document: reviewDocument,
          proposed: "receipt",
        }}
      />,
    );
    click(`Ja, ${t.types.receipt}`);
    expect((await screen.findByRole("alert")).textContent).toBe(
      "Dokumentet är redan antaget.",
    );
    expect(writes()[0].body).toEqual({ doc_type: "receipt" });
    expect(toast).not.toHaveBeenCalled();
  });

  it("offers both readings of a field and saves the one picked", async () => {
    await show(<QuestionCard question={fieldQuestion([12500, 15000])} />);
    expect(
      screen.getByText("Två läsningar: 12500 · s. 1 och 15000 · s. 2."),
    ).toBeTruthy();
    click("15000 · s. 2");
    await waitFor(() => expect(toast).toHaveBeenCalled());
    expect(writes()).toEqual([
      {
        path: "POST /documents/d1/extraction/fields",
        body: { fields: { monthly_rent: 15000 } },
      },
    ]);
    expect(toast.mock.calls[0][0].title).toMatch(
      /sparad som 15000\. 1 fält kvar\.$/,
    );
  });

  it("one reading is confirmed with yes", async () => {
    await show(<QuestionCard question={fieldQuestion([12500])} />);
    click(t.question_yes);
    await waitFor(() => expect(writes()).toHaveLength(1));
  });

  it("applies a settings mismatch before closing the finding", async () => {
    await show(
      <QuestionCard
        question={finding("settings_mismatch", {
          field: "moms_period",
          current: "monthly",
          proposed: "quarterly",
        })}
      />,
    );
    click(t.finding_apply);
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith({ title: t.finding_applied }),
    );
    expect(writes()).toEqual([
      { path: "PUT /settings", body: { moms_period: "quarterly" } },
      { path: "POST /arkiv/findings/f1", body: { resolution: "applied" } },
    ]);
  });

  it("an expected document that does not exist is dismissed with that note", async () => {
    await show(
      <QuestionCard
        question={finding("document_expected", {
          rule: "rental",
          evidence: { cost_months: 4, balance_months: 9 },
        })}
      />,
    );
    expect(screen.getByText(/i 9 månader/)).toBeTruthy();
    click(t.finding_not_exists);
    await waitFor(() => expect(writes()).toHaveLength(1));
    expect(writes()[0].body).toEqual({
      resolution: "dismissed",
      note: "not_exists",
    });
  });

  it("a viewer reads the question and answers nothing", async () => {
    state.role = "viewer";
    await show(<QuestionCard question={fieldQuestion([12500])} />);
    expect(
      screen.getByRole("button", { name: t.question_yes }).closest("fieldset"),
    ).toHaveProperty("disabled", true);
  });

  it("opens the sheet on the question it came from, and none for a finding", () => {
    expect(decisionDocumentFor(fieldQuestion([1]))).toMatchObject({
      document_id: "d1",
      question: "fields",
      doc_type: "agreement.rental",
    });
    expect(
      decisionDocumentFor({
        id: "held:d1",
        kind: "held",
        document: reviewDocument,
      }),
    ).toMatchObject({
      question: "held",
      relevance_reason: "Ställd till någon annan",
      suggested_type: "payment receipt",
    });
    expect(decisionDocumentFor(finding("document_expected", {}))).toBeNull();
  });
});

const read = (value: string | number, more: object = {}) => ({
  value,
  normalized: value,
  page: 1,
  quote: null,
  bbox: null,
  confidence: 1,
  method: "consensus" as const,
  readings: [],
  ...more,
});
const extraction: ExtractionView = {
  extraction_id: "x1",
  document_id: "d1",
  schema_type: "agreement.rental",
  schema_version: 1,
  pass: "consensus",
  payload: {
    landlord_name: read("Fastighets AB"),
    premises_address: read("Vasagatan 12"),
    monthly_rent: read(12500, {
      readings: [
        { value: 12500, page: 1, quote: "Hyran är 12 500 kr" },
        { value: 15000, page: 2, quote: null },
      ],
    }),
  },
  validation: [],
  review_fields: ["monthly_rent"],
  fields: [
    { name: "landlord_name", kind: "text", required: true },
    { name: "premises_address", kind: "text" },
    { name: "monthly_rent", kind: "amount", required: true },
  ],
  created_at: "2026-03-01T10:00:00Z",
};
const decision = (more: Partial<DecisionDocument> = {}): DecisionDocument => ({
  document_id: "d1",
  file_name: "avi.pdf",
  created_at: "2026-03-01T10:00:00Z",
  page_count: 2,
  doc_type: "other",
  question: "type",
  ...more,
});

describe("DocumentDecision", () => {
  const saved = vi.fn();
  const failed = vi.fn();
  const sheet = (doc: DecisionDocument | null) =>
    show(
      <DocumentDecision
        doc={doc}
        onClose={() => {}}
        onSaved={saved}
        onFailed={failed}
      />,
    );
  beforeEach(() => {
    saved.mockReset();
    failed.mockReset();
  });

  it("asks nothing while closed", async () => {
    await sheet(null);
    expect(api.calls).toEqual([]);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("proposes the type the model's own words name, not Övrigt", async () => {
    await sheet(decision({ suggested_type: "payment receipt" }));
    click(`Spara som ${t.types.receipt}`);
    await waitFor(() => expect(saved).toHaveBeenCalledWith(t.type_saved));
    expect(writes()).toEqual([
      {
        path: "POST /documents/d1/classification",
        body: { doc_type: "receipt" },
      },
    ]);
  });

  it("a held document is admitted with its reason before the type is set", async () => {
    await sheet(decision({ question: "held", doc_type: "supplier_invoice" }));
    fireEvent.change(screen.getByPlaceholderText(t.reason_placeholder), {
      target: { value: " vår bil " },
    });
    click(t.types.receipt);
    click(`Spara som ${t.types.receipt}`);
    await waitFor(() => expect(saved).toHaveBeenCalledWith(t.admitted));
    expect(writes()).toEqual([
      {
        path: "POST /documents/d1/admission",
        body: { decision: "admit", reason: "vår bil" },
      },
      {
        path: "POST /documents/d1/classification",
        body: { doc_type: "receipt" },
      },
    ]);
  });

  it("settles the disputed field, showing the primary fields first", async () => {
    api.answers["GET /documents/d1/extraction"] = () =>
      Response.json({ data: extraction });
    await sheet(decision({ question: "fields", doc_type: "agreement.rental" }));
    expect(await screen.findByText("Fastighets AB")).toBeTruthy();
    expect(screen.queryByText("Vasagatan 12")).toBeNull();
    expect(screen.getByText("Hyran är 12 500 kr")).toBeTruthy();
    fireEvent.click(screen.getByText("Visa alla 2 fält"));
    expect(screen.getByText("Vasagatan 12")).toBeTruthy();
    click("15000 · s. 2");
    click(t.confirm_fields);
    await waitFor(() => expect(saved).toHaveBeenCalledWith(t.fields_saved));
    expect(writes()).toEqual([
      {
        path: "POST /documents/d1/extraction/fields",
        body: { fields: { monthly_rent: "15000" } },
      },
    ]);
  });

  it("a refused save says why by the buttons", async () => {
    api.answers["POST /documents/d1/admission"] = refusal;
    await sheet(decision({ question: "held", doc_type: "receipt" }));
    click(t.discard);
    expect((await screen.findByRole("alert")).textContent).toBe(
      "Dokumentet är redan antaget.",
    );
    expect(writes()[0].body).toEqual({ decision: "discard" });
    expect(failed).toHaveBeenCalled();
    expect(saved).not.toHaveBeenCalled();
  });
});

const record: DocumentRecordView = {
  document_id: "d1",
  file_name: "hyra.pdf",
  mime_type: "application/pdf",
  title: "Hyresavtal Vasagatan",
  created_at: "2026-03-01T10:00:00Z",
  page_count: 3,
  doc_type: "agreement.rental",
  admission_state: "admitted",
  read: { state: "read", lane: "live" },
  journal_entry: { id: "j1", voucher: "A12" },
  deletable: true,
  classification: null,
  line_items: [
    {
      description: "Hyra mars",
      quantity: 1,
      unit_price: 12500,
      line_total: 12500,
      vat_rate: 25,
    },
  ],
  record: {
    extraction_id: "x1",
    schema_type: "agreement.rental",
    pass: "consensus",
    review_fields: [],
    fields: [
      ["landlord_name", "Fastighets AB"],
      ["premises_address", "Vasagatan 12"],
      ["monthly_rent", 12500],
    ].map(([field, value]) => ({
      field: String(field),
      label: String(field),
      value,
      page: 2,
      quote: null,
      confidence: 1,
      under_review: false,
    })),
  },
  facts: [
    ["f1", "Känd motpart", "Fastighets AB"],
    ["f2", "Säte", "Stockholm"],
  ].map(([fact_id, label, value_text]) => ({
    fact_id,
    predicate: "p",
    label,
    value_text,
    valid_from: null,
    sys_from: "2026-03-01",
    source_kind: "document",
    superseded_by: false,
  })),
  links: [
    {
      link_id: "l1",
      target_kind: "party",
      target_id: "p1",
      basis: "guessed",
      method: "name",
      label: "Fastighets AB (part)",
      href: "/parties?party=p1",
    },
  ],
  agreement: { id: "a1", title: "Hyresavtalet" },
};

describe("DocumentRecord", () => {
  beforeEach(() => {
    api.answers["GET /arkiv/documents/d1"] = () =>
      Response.json({ data: record });
  });

  it("shows the primary fields, folds a fact onto its field and lists the rest", async () => {
    await show(<DocumentRecord documentId="d1" />);
    const landlord = await screen.findByText("Fastighets AB");
    expect(landlord.textContent).toContain(t.record_fact_chip);
    expect(screen.queryByText("Känd motpart")).toBeNull();
    expect(screen.getByText("Stockholm")).toBeTruthy();
    expect(screen.queryByText("Vasagatan 12")).toBeNull();
    fireEvent.click(screen.getByText("Visa alla 3 fält"));
    expect(screen.getByText("Vasagatan 12")).toBeTruthy();
    expect(screen.getByText("Hyra mars")).toBeTruthy();
    expect(screen.getByText("25 %")).toBeTruthy();
    expect(screen.getByText("Hyresavtalet").getAttribute("href")).toBe(
      "/arkiv/avtal/a1",
    );
    expect(screen.getByText(t.link_guessed)).toBeTruthy();
  });

  it("opens the text at the page of a search hit", async () => {
    api.answers["GET /documents/d1/text"] = () =>
      Response.json({
        data: {
          document_id: "d1",
          page_count: 2,
          pages: [
            { page_no: 1, text: "Första", reader: "r" },
            { page_no: 2, text: "Andra", reader: "r" },
          ],
          truncated: false,
        },
      });
    await show(<DocumentRecord documentId="d1" initialPage={2} />);
    expect(await screen.findByText("Andra")).toBeTruthy();
    expect(screen.getByTestId("viewer").textContent).toBe("2");
    await waitFor(() =>
      expect(Element.prototype.scrollIntoView).toHaveBeenCalled(),
    );
    const [hit] = vi.mocked(Element.prototype.scrollIntoView).mock.contexts;
    expect((hit as Element).id).toBe("arkiv-page-2");
  });

  it("sends a PDF for signing, and not another file type", async () => {
    await show(<DocumentRecord documentId="d1" />);
    await screen.findByText("Stockholm");
    click(t.record_request_signature);
    expect(screen.getByTestId("sign")).toBeTruthy();
    cleanup();
    api.answers["GET /arkiv/documents/d1"] = () =>
      Response.json({ data: { ...record, mime_type: "image/png" } });
    await show(<DocumentRecord documentId="d1" />);
    await screen.findByText("Stockholm");
    expect(
      screen.queryByRole("button", { name: t.record_request_signature }),
    ).toBeNull();
  });

  const remove = async () => {
    const history = await show(<DocumentRecord documentId="d1" />);
    await screen.findByText("Stockholm");
    fireEvent.keyDown(
      screen.getByRole("button", { name: t.record_more_actions }),
      { key: "Enter" },
    );
    fireEvent.click(await screen.findByRole("menuitem"));
    expect(
      await screen.findByText(/Hyresavtalet/, { selector: "p" }),
    ).toBeTruthy();
    click(t.record_delete_confirm);
    return history;
  };

  it("deletes after a confirm that names the agreement going with it", async () => {
    const history = await remove();
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith({ title: t.record_deleted }),
    );
    expect(writes()).toEqual([
      { path: "DELETE /documents/d1", body: undefined },
    ]);
    expect(history.location.href).toBe("/arkiv");
    expect(history.length).toBe(2);
  });

  it("a refused delete shows the server's reason and stays", async () => {
    api.answers["DELETE /documents/d1"] = refusal;
    const history = await remove();
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith({
        title: t.record_delete_failed,
        description: "Dokumentet är redan antaget.",
        variant: "destructive",
      }),
    );
    expect(history.length).toBe(1);
  });

  it("offers no delete where the server would refuse one", async () => {
    api.answers["GET /arkiv/documents/d1"] = () =>
      Response.json({ data: { ...record, deletable: false } });
    await show(<DocumentRecord documentId="d1" />);
    await screen.findByText("Stockholm");
    expect(
      screen.queryByRole("button", { name: t.record_more_actions }),
    ).toBeNull();
  });

  it("tells a missing document from a failed read", async () => {
    api.answers["GET /arkiv/documents/d1"] = () =>
      new Response("{}", { status: 404 });
    await show(<DocumentRecord documentId="d1" />);
    expect(await screen.findByText(t.document_not_found)).toBeTruthy();
    cleanup();
    api.answers["GET /arkiv/documents/d1"] = () =>
      new Response("{}", { status: 500 });
    await show(<DocumentRecord documentId="d1" />);
    const retry = await screen.findByText(sv.common.retry);
    api.answers["GET /arkiv/documents/d1"] = () =>
      Response.json({ data: record });
    fireEvent.click(retry);
    expect(await screen.findByText("Stockholm")).toBeTruthy();
  });
});

describe("UploadDrop", () => {
  const view = (more: Partial<PipelineView>): PipelineView => ({
    document_id: "d1",
    file_name: "avtal.pdf",
    title: "avtal.pdf",
    doc_type: null,
    admission_state: "admitted",
    stage: "reading",
    steps: {
      read: "running",
      classify: "none",
      extract: "none",
      derive: "none",
    },
    landed: null,
    error: null,
    ...more,
  });
  const landed = view({
    stage: "landed",
    title: "Vasagatan 12",
    doc_type: "agreement.rental",
    landed: {
      kind: "agreement",
      href: "/arkiv/avtal/a1",
      label: "Vasagatan",
      matched: false,
    },
  });
  const drop = async () => {
    const zone = screen.getByText(t.upload_title).parentElement as HTMLElement;
    await act(async () => {
      fireEvent.drop(zone, {
        dataTransfer: { files: [new File(["x"], "avtal.pdf")] },
      });
    });
  };
  const PIPELINE = "GET /documents/d1/pipeline?advance=1";

  it("follows a dropped file until it lands, says where, and lets the row go", async () => {
    vi.useFakeTimers();
    upload.mockResolvedValue({
      ok: true,
      documentId: "d1",
      deduplicated: true,
    });
    api.answers[PIPELINE] = () => Response.json({ data: view({}) });
    const onLanded = vi.fn();
    await show(<UploadDrop onLanded={onLanded} />);
    await drop();
    expect(screen.getByText("avtal.pdf")).toBeTruthy();
    expect(screen.getByText(t.upload_already_archived)).toBeTruthy();
    expect(onLanded).not.toHaveBeenCalled();
    api.answers[PIPELINE] = () => Response.json({ data: landed });
    await act(() => vi.advanceTimersByTimeAsync(1500));
    expect(onLanded).toHaveBeenCalledWith(landed);
    const link = screen.getByRole("link");
    expect(link.getAttribute("href")).toBe("/arkiv/avtal/a1");
    expect(link.textContent).toBe(`→ ${t.landed_agreement}: Vasagatan`);
    expect(screen.getByText(t.types.agreement.rental)).toBeTruthy();
    expect(screen.getByText("Vasagatan 12")).toBeTruthy();
    await act(() => vi.advanceTimersByTimeAsync(3800));
    expect(screen.queryByRole("listitem")).toBeNull();
    expect(api.calls).toHaveLength(2);
  });

  it("says when the upload or the reading failed", async () => {
    upload.mockResolvedValueOnce({ ok: false, status: 0, body: null });
    await show(<UploadDrop />);
    await drop();
    expect(await screen.findByText(t.upload_failed)).toBeTruthy();
    expect(api.calls).toEqual([]);
    upload.mockResolvedValueOnce({
      ok: true,
      documentId: "d1",
      deduplicated: false,
    });
    api.answers[PIPELINE] = () =>
      Response.json({ data: view({ stage: "failed" }) });
    await drop();
    expect(await screen.findByText(t.stage_failed)).toBeTruthy();
  });
});
