// @vitest-environment jsdom
// Fortknox: Accounted has no test of the section. These cover the wiring the port changed (the API paths, the fetched
// preview and download) and each outcome of a submission, with connected filing released.
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";
import { DigitalInlamning } from "./DigitalInlamning";

vi.mock("@/lib/bokslut/arsredovisning/capabilities", () => ({
  CONNECTED_FILING_PUBLIC_RELEASED: true,
}));
const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const openApiFile = vi.hoisted(() => vi.fn());
vi.mock("@/lib/bookkeeping/api-file", () => ({ openApiFile }));
const toast = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));
const lock = vi.hoisted(() => ({ canWrite: true, lockedTitle: undefined }));
vi.mock("@/components/ui/viewer-lock", () => ({ useViewerLock: () => lock }));

const PERIOD = "/bookkeeping/fiscal-periods/p1/arsredovisning";
const EXT = "/extensions/ext/bolagsverket";
const strings = sv.annualReportStudio.revisor_filing;

const VERSION = {
  id: "v1",
  version_number: 3,
  status: "signed",
  framework: "k2",
  content_hash: "abc",
  taxonomy_version: null,
  entry_point: null,
  finalized_at: null,
  created_at: "2026-03-01T10:00:00Z",
  digital_filing_eligible: true,
  certificate_signer: {
    first_name: "Anna",
    last_name: "Ek",
    role: "Styrelseordförande",
  },
};

const SUBMISSION = {
  id: "s1",
  status: "uploaded",
  handling_typ: "arsredovisning_komplett",
  environment: "test",
  kontrollsumma: null,
  sha256_checksumma: null,
  bolagsverket_url: "https://bv.example/s1",
  undertecknare_namn: "Anna Ek",
  kontrollera_utfall: null,
  error_message: null,
  uploaded_at: null,
  registered_at: null,
  created_at: "2026-03-02T10:00:00Z",
  annual_report_version_id: "v1",
  archive_status: "stored",
};

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}

type Routes = Record<string, () => Response>;

/** The routes by "METHOD path"; a request not listed fails the test. */
function serve(routes: Routes) {
  apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
    const key = `${init?.method ?? "GET"} ${path}`;
    const route = routes[key];
    if (!route) throw new Error(`unexpected request ${key}`);
    return route();
  });
}

function open(extra: Routes = {}, submissions: unknown[] = []): Routes {
  return {
    [`GET ${PERIOD}/versions`]: () => json({ data: [VERSION] }),
    [`GET ${EXT}/status`]: () =>
      json({ data: { filing_enabled: true, environment: "test" } }),
    [`GET ${EXT}/submissions?fiscal_period_id=p1`]: () =>
      json({ data: submissions }),
    [`GET ${EXT}/grunduppgifter`]: () => json({}, 404),
    [`GET ${EXT}/arendestatus`]: () => json({}, 404),
    ...extra,
  };
}

function show(routes: Routes) {
  serve(routes);
  return render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <DigitalInlamning periodId="p1" />
    </IntlProvider>,
  );
}

const button = (name: string) =>
  screen.getByRole<HTMLButtonElement>("button", { name });
const field = (name: string) => screen.getByLabelText<HTMLInputElement>(name);
const type = (name: string, value: string) =>
  fireEvent.change(field(name), { target: { value } });

function posted(path: string) {
  return apiFetch.mock.calls
    .filter(([p, init]) => p === path && init?.method === "POST")
    .map(([, init]) => JSON.parse(init.body));
}

async function fillAndSubmit() {
  await waitFor(() =>
    expect(field("Undertecknarens förnamn").value).toBe("Anna"),
  );
  type("Ditt personnummer (avsändare)", "19800101-1234");
  type("Undertecknarens personnummer", "198502021234");
  type("Undertecknarens e-post", " anna@ek.se ");
  fireEvent.click(button("Kontrollera och skicka in"));
}

beforeEach(() => {
  lock.canWrite = true;
  vi.stubGlobal(
    "URL",
    Object.assign(URL, {
      createObjectURL: vi.fn(() => "blob:ixbrl"),
      revokeObjectURL: vi.fn(),
    }),
  );
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.resetAllMocks();
});

describe("DigitalInlamning: granska", () => {
  it("previews the signed version's document from fetched bytes and releases them when hidden", async () => {
    show(
      open({
        [`GET ${PERIOD}/ixbrl?version=v1`]: () => new Response("<html/>"),
      }),
    );
    await screen.findByLabelText("Undertecknarens förnamn");
    fireEvent.click(button("Förhandsgranska iXBRL"));
    const frame = screen.getByTitle(
      "Förhandsgranskning av årsredovisning (iXBRL)",
    );
    await waitFor(() => expect(frame.getAttribute("src")).toBe("blob:ixbrl"));
    fireEvent.click(button("Dölj förhandsgranskning"));
    expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:ixbrl");
  });

  it("says why a preview was refused", async () => {
    show(
      open({
        [`GET ${PERIOD}/ixbrl?version=v1`]: () =>
          json(
            { error: { code: "X_REFUSED", message: "Perioden saknar data." } },
            409,
          ),
      }),
    );
    await screen.findByLabelText("Undertecknarens förnamn");
    fireEvent.click(button("Förhandsgranska iXBRL"));
    await screen.findByText("Perioden saknar data.");
  });

  it("downloads the version's file and toasts a refused download", async () => {
    show(open());
    await screen.findByLabelText("Undertecknarens förnamn");
    openApiFile.mockResolvedValue({
      ok: false,
      status: 409,
      body: { error: { code: "X_REFUSED", message: "Perioden saknar data." } },
    });
    fireEvent.click(button("Ladda ner tekniskt iXBRL-underlag"));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith({
        title: "Kunde inte ladda ner iXBRL-underlaget",
        description: "Perioden saknar data.",
        variant: "destructive",
      }),
    );
    expect(openApiFile).toHaveBeenCalledWith(
      `${PERIOD}/ixbrl?download=1&version=v1`,
    );
  });

  it("blocks the filing on the validation's errors", async () => {
    show(
      open({
        [`GET ${PERIOD}/ixbrl/validate?version=v1`]: () =>
          json({
            data: {
              ok: false,
              issues: [
                { code: "E1", severity: "error", message: "Balansen fel" },
                { code: "W1", severity: "warn", message: "Text saknas" },
              ],
              error_count: 1,
              warning_count: 1,
              generated_bytes: 10,
              entry_point: "k2",
            },
          }),
      }),
    );
    await screen.findByLabelText("Undertecknarens förnamn");
    expect(button("Kontrollera och skicka in").disabled).toBe(false);
    fireEvent.click(button("Validera"));
    await screen.findByText("Balansen fel");
    screen.getByText("1 fel");
    screen.getByText("1 varningar");
    expect(button("Kontrollera och skicka in").disabled).toBe(true);
  });
});

describe("DigitalInlamning: skicka in", () => {
  it("reads a 404 on the status route as an integration that is not enabled", async () => {
    show(open({ [`GET ${EXT}/status`]: () => json({}, 404) }));
    await screen.findByRole("link", { name: "Lämna in hos Bolagsverket" });
    expect(screen.queryByText("Inlämningsstatus")).toBeNull();
  });

  it("keeps the form away while the filing gate is closed", async () => {
    show(
      open({
        [`GET ${EXT}/status`]: () => json({ data: { filing_enabled: false } }),
      }),
    );
    await screen.findByText(/säkerhetsgrinden för inlämning är stängd/);
    expect(screen.queryByText("Kontrollera och skicka in")).toBeNull();
  });

  it("takes the terms first, then files the signed version for its certificate signer", async () => {
    const answers = [
      {
        outcome: "avtal_required",
        avtalstext: "Villkor",
        avtalstextAndrad: "2026-01-01",
      },
      {
        outcome: "uploaded",
        submissionId: "s1",
        url: "https://bv.example/sign",
        utfall: [],
      },
    ];
    show(
      open({
        [`POST ${EXT}/submissions`]: () => json({ data: answers.shift() }),
      }),
    );
    await fillAndSubmit();
    await screen.findByText("Villkor");
    const submit = button("Godkänn villkoren och skicka in");
    expect(submit.disabled).toBe(true);
    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(submit);

    const link = await screen.findByRole("link", {
      name: "Signera hos Bolagsverket",
    });
    expect(link.getAttribute("href")).toBe("https://bv.example/sign");
    const first = {
      fiscal_period_id: "p1",
      annual_report_version_id: "v1",
      avsandare_pnr: "198001011234",
      undertecknare: {
        pnr: "198502021234",
        fornamn: "Anna",
        efternamn: "Ek",
        roll: "Styrelseledamot",
        epost: "anna@ek.se",
      },
    };
    expect(posted(`${EXT}/submissions`)).toEqual([
      first,
      { ...first, accepted_avtalstext_andrad: "2026-01-01" },
    ]);
  });

  it("offers to file despite warnings, not despite errors", async () => {
    const stopped = (typ: string) => ({
      outcome: "kontrollera_stopped",
      submissionId: "s1",
      utfall: [{ kod: "1020", text: "Kontrollen", typ }],
    });
    const answers = [stopped("warn"), stopped("ERROR")];
    show(
      open({
        [`POST ${EXT}/submissions`]: () => json({ data: answers.shift() }),
      }),
    );
    await fillAndSubmit();
    fireEvent.click(
      await screen.findByRole("button", { name: "Skicka in trots varningar" }),
    );
    await waitFor(() =>
      expect(posted(`${EXT}/submissions`)[1]?.ignore_warnings).toBe(true),
    );
    await screen.findByText("1020");
    expect(screen.queryByText("Skicka in trots varningar")).toBeNull();
  });

  it("refuses a personnummer it cannot read before anything is sent", async () => {
    show(open());
    await waitFor(() =>
      expect(field("Undertecknarens förnamn").value).toBe("Anna"),
    );
    type("Ditt personnummer (avsändare)", "123");
    fireEvent.click(button("Kontrollera och skicka in"));
    expect(toast).toHaveBeenCalledWith({
      title: "Ange personnummer med 10 eller 12 siffror",
      variant: "destructive",
    });
    expect(posted(`${EXT}/submissions`)).toEqual([]);
  });

  it("is locked for a viewer", async () => {
    lock.canWrite = false;
    show(open());
    await waitFor(() =>
      expect(field("Undertecknarens förnamn").value).toBe("Anna"),
    );
    expect(button("Kontrollera och skicka in").disabled).toBe(true);
  });

  it("uploads the revisor's file as base64 once the report waits for it", async () => {
    show(
      open(
        {
          [`POST ${EXT}/revisionsberattelse`]: () =>
            json({
              data: {
                outcome: "uploaded",
                submissionId: "s2",
                url: "https://bv.example/rb",
                utfall: [],
              },
            }),
        },
        [{ ...SUBMISSION, handling_typ: "arsredovisning_kompletteras" }],
      ),
    );
    const file = await screen.findByLabelText(strings.file_label);
    const bytes = new TextEncoder().encode("<html>åäö</html>");
    fireEvent.change(file, {
      target: { files: [{ arrayBuffer: async () => bytes.buffer }] },
    });
    type("Ditt personnummer (avsändare)", "198001011234");
    type(strings.pnr_label, "197003031234");
    type(strings.first_name_label, "Rut");
    type(strings.last_name_label, "Berg");
    type(strings.email_label, "rut@byra.se");
    fireEvent.click(button(strings.submit));

    await screen.findByRole("link", { name: strings.open_at_bolagsverket });
    expect(posted(`${EXT}/revisionsberattelse`)).toEqual([
      {
        fiscal_period_id: "p1",
        avsandare_pnr: "198001011234",
        undertecknare: {
          pnr: "197003031234",
          fornamn: "Rut",
          efternamn: "Berg",
          epost: "rut@byra.se",
        },
        fil: Buffer.from(bytes).toString("base64"),
      },
    ]);
  });
});

describe("DigitalInlamning: status", () => {
  it("lists the submissions with their state and polls for events", async () => {
    show(
      open({ [`POST ${EXT}/poll-events`]: () => json({ data: {} }) }, [
        SUBMISSION,
        { ...SUBMISSION, id: "s2", status: "forelagd" },
      ]),
    );
    await screen.findByText("Uppladdad: väntar på signering");
    screen.getByText("Föreläggande: åtgärd krävs");
    expect(
      screen
        .getAllByRole("link", { name: "Signera" })
        .map((a) => a.getAttribute("href")),
    ).toEqual(["https://bv.example/s1"]);
    fireEvent.click(button("Uppdatera status"));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith({
        title: "Status uppdaterad från Bolagsverket",
      }),
    );
  });

  it("shows a failed history with a retry", async () => {
    const path = `GET ${EXT}/submissions?fiscal_period_id=p1`;
    const routes = open({ [path]: () => json({}, 500) });
    show(routes);
    await screen.findByText("Kunde inte hämta inlämningshistoriken");
    routes[path] = () => json({ data: [] });
    fireEvent.click(button(sv.common.retry));
    await screen.findByText("Inga inlämningar ännu.");
  });
});
