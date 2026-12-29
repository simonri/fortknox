import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({ apiFetch: vi.fn() }));
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch: mocks.apiFetch }));

import { apiBaseUrl } from "@/lib/api-base-url";
import {
  SIEJobFailedError,
  uploadSIEFile,
  waitForSIEJob,
} from "./sie-job-client";

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });

beforeEach(() => {
  mocks.apiFetch.mockReset();
});

describe("waitForSIEJob", () => {
  it("throws a typed failure carrying the job reason, its errors and the import reference", async () => {
    mocks.apiFetch.mockResolvedValueOnce(
      json({
        data: {
          id: "imp-1",
          job_state: "failed",
          chunks_done: 3,
          chunks_total: 9,
          error_message:
            "SIE-verifikation LESSLIE2 (2025-01-02) ligger utanför räkenskapsåret.",
          job_result: {
            errors: ["Verifikation A 12 balanserar inte (differens: 1.00 kr)"],
          },
        },
      }),
    );
    const error = await waitForSIEJob("imp-1").catch((e: unknown) => e);
    expect(error).toBeInstanceOf(SIEJobFailedError);
    expect((error as SIEJobFailedError).message).toBe(
      "SIE-verifikation LESSLIE2 (2025-01-02) ligger utanför räkenskapsåret.\n" +
        "• Verifikation A 12 balanserar inte (differens: 1.00 kr)\n" +
        "Referens: import imp-1",
    );
    expect((error as SIEJobFailedError).job.chunks_done).toBe(3);
  });

  it("points a paused job at the import history", async () => {
    mocks.apiFetch.mockResolvedValueOnce(
      json({
        data: {
          id: "imp-2",
          job_state: "paused",
          error_message: null,
          job_result: null,
        },
      }),
    );
    const error = await waitForSIEJob("imp-2").catch((e: unknown) => e);
    expect((error as SIEJobFailedError).failure.message).toBe(
      "Importen behöver granskas. Fortsätt eller ångra under Importhistorik.",
    );
  });

  it("returns the result of a completed job", async () => {
    mocks.apiFetch.mockResolvedValueOnce(
      json({
        data: {
          id: "imp-3",
          job_state: "completed",
          job_result: { success: true, errors: [] },
        },
      }),
    );
    await expect(waitForSIEJob("imp-3")).resolves.toMatchObject({
      success: true,
    });
  });

  it("stops polling when the caller gives up", async () => {
    mocks.apiFetch.mockImplementation(async () =>
      json({ data: { id: "imp-4", job_state: "running" } }),
    );
    const controller = new AbortController();
    const waiting = waitForSIEJob(
      "imp-4",
      () => controller.abort(new Error("Avbruten")),
      controller.signal,
    );
    await expect(waiting).rejects.toThrow("Avbruten");
    expect(mocks.apiFetch).toHaveBeenCalledTimes(1);
  });
});

describe("uploadSIEFile", () => {
  const put = vi.fn();
  const file = new File(["#FLAGGA 0\n"], "export.se");
  const path = "company-1/sie-intake/0f8fad5b.se";

  beforeEach(() => {
    put.mockReset();
    vi.stubGlobal("fetch", put);
    mocks.apiFetch.mockResolvedValueOnce(
      json({ data: { path, token: "a+b" } }, 201),
    );
  });
  afterEach(() => vi.unstubAllGlobals());

  it("sends the bytes to the signed storage address and answers its path", async () => {
    put.mockResolvedValueOnce(json({ Key: path }));
    await expect(uploadSIEFile(file)).resolves.toBe(path);
    expect(mocks.apiFetch.mock.calls[0]).toEqual([
      "/import/sie/upload",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({ filename: "export.se", size: 10 }),
      }),
    ]);
    const [url, init] = put.mock.calls[0];
    expect(url).toBe(
      `${apiBaseUrl()}/storage/v1/object/upload/sign/sie-files/${path}?token=a%2Bb`,
    );
    expect(init).toMatchObject({ method: "PUT", body: file });
  });

  it("throws the refusal of the storage", async () => {
    put.mockResolvedValueOnce(
      json({ message: "The resource already exists" }, 409),
    );
    await expect(uploadSIEFile(file)).rejects.toThrow(
      "The resource already exists",
    );
  });
});
