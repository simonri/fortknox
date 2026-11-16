// apiFetch runs in node here: jsdom's FormData and Blob are not the fetch implementation's, so a multipart body
// built from them cannot be read back from the captured Request.

import { afterEach, describe, expect, it, vi } from "vitest";
import { apiFetch } from "./api-fetch";

// apiFetch's FormData body (integrations_core.web.04, the inbox upload): it must go out as multipart with the
// browser's boundary, not under the generated client's default JSON Content-Type; a string body keeps it.

afterEach(() => {
  vi.unstubAllGlobals();
});

function capture() {
  const seen: Request[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      seen.push(request);
      return new Response(JSON.stringify({ data: { ok: true } }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }),
  );
  return seen;
}

describe("apiFetch", () => {
  it("sends a FormData body as multipart, without the JSON Content-Type", async () => {
    const seen = capture();
    const form = new FormData();
    form.append(
      "file",
      new Blob(["%PDF"], { type: "application/pdf" }),
      "a.pdf",
    );
    const res = await apiFetch("/extensions/ext/invoice-inbox/upload", {
      method: "POST",
      body: form,
    });
    expect(res.status).toBe(200);
    expect(seen).toHaveLength(1);
    const type = seen[0].headers.get("Content-Type") ?? "";
    expect(type).not.toContain("application/json");
    expect(type).toMatch(/^multipart\/form-data; boundary=/);
    const sent = await seen[0].formData();
    expect((sent.get("file") as File).name).toBe("a.pdf");
  });

  it("keeps the caller's other headers on a FormData body", async () => {
    const seen = capture();
    const form = new FormData();
    form.append("note", "x");
    await apiFetch("/extensions/ext/invoice-inbox/upload", {
      method: "POST",
      body: form,
      headers: { "X-Upload-Size": "4" },
    });
    expect(seen[0].headers.get("X-Upload-Size")).toBe("4");
  });

  it("sends a string body as given, with the JSON Content-Type", async () => {
    const seen = capture();
    await apiFetch("/expense-claims", {
      method: "POST",
      body: JSON.stringify({ a: 1 }),
    });
    expect(seen[0].headers.get("Content-Type")).toBe("application/json");
    expect(await seen[0].text()).toBe('{"a":1}');
  });
});
