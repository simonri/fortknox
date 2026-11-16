import { describe, expect, it, vi } from "vitest";
import { toApiError } from "@/lib/api-error";
import { makeQueryClient } from "./react-query";

const toast = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({ toast }));
const captureException = vi.hoisted(() => vi.fn());
vi.mock("@/lib/report-error", () => ({ captureException }));

const apiError = (status: number, detail?: string) =>
  toApiError(detail ? { detail } : {}, new Response(null, { status }));

async function runMutation(
  options: { onError?: () => void; meta?: Record<string, unknown> },
  error: unknown,
) {
  const queryClient = makeQueryClient();
  const mutation = queryClient.getMutationCache().build(queryClient, {
    ...options,
    mutationFn: () => Promise.reject(error),
  });
  await mutation.execute(undefined).catch(() => {});
}

describe("mutation errors", () => {
  it("toast the API's message when the mutation doesn't handle them", async () => {
    toast.mockClear();
    await runMutation({}, apiError(409, "Name already taken"));
    expect(toast).toHaveBeenCalledWith({
      variant: "destructive",
      title: "Name already taken",
    });
  });

  it("are left to mutations that handle them or opt out", async () => {
    toast.mockClear();
    await runMutation({ onError: () => {} }, apiError(500));
    await runMutation({ meta: { errorToast: false } }, apiError(500));
    // Not from the API client.
    await runMutation({}, new Error("EACCES"));
    expect(toast).not.toHaveBeenCalled();
  });
});

describe("query errors", () => {
  async function failQuery(error: unknown, meta?: Record<string, unknown>) {
    const queryClient = makeQueryClient();
    await queryClient
      .fetchQuery({
        queryKey: ["thing", { text: "Storgatan 1" }],
        queryFn: () => Promise.reject(error),
        retry: false,
        meta,
      })
      .catch(() => {});
  }

  it("report server faults and rejected requests", async () => {
    captureException.mockClear();
    const consoleError = vi
      .spyOn(console, "error")
      .mockImplementation(() => {});
    await failQuery(apiError(500));
    await failQuery(apiError(422));
    expect(captureException).toHaveBeenCalledTimes(2);
    consoleError.mockRestore();
  });

  it("leave out a private key, such as what someone typed", async () => {
    captureException.mockClear();
    const consoleError = vi
      .spyOn(console, "error")
      .mockImplementation(() => {});
    await failQuery(apiError(502), { privateKey: true });
    await failQuery(apiError(502));

    const [[, hidden], [, shown]] = captureException.mock.calls;
    expect(hidden.queryKey).toBe("[private]");
    expect(JSON.stringify(consoleError.mock.calls[0])).not.toContain(
      "Storgatan",
    );
    expect(shown.queryKey).toContain("Storgatan 1");
    consoleError.mockRestore();
  });

  it("don't report what the user or the network caused", async () => {
    captureException.mockClear();
    await failQuery(apiError(404));
    await failQuery(apiError(401));
    await failQuery(toApiError(new TypeError("Failed to fetch")));
    expect(captureException).not.toHaveBeenCalled();
  });
});
