// @vitest-environment jsdom
/**
 * Fortknox-only cases (Accounted had no test of use-attribution.ts): the members read is one cached query per
 * company, a member is named by full name else e-mail, and a failed read or a missing company leaves the person out.
 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  type CompanyContextValue,
  CompanyProvider,
} from "@/contexts/CompanyContext";
import sv from "@/messages/sv.json";
import { useAttribution } from "./use-attribution";

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));

let client: QueryClient;

beforeEach(() => {
  apiFetch.mockReset();
  client = new QueryClient({ defaultOptions: { queries: { retry: 3 } } });
});

afterEach(() => {
  cleanup();
});

function wrapper(companyId: string | null) {
  const value = {
    company: companyId ? { id: companyId } : null,
  } as unknown as CompanyContextValue;
  return ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>
      <IntlProvider locale="sv" messages={sv} onError={() => {}}>
        <CompanyProvider value={value}>{children}</CompanyProvider>
      </IntlProvider>
    </QueryClientProvider>
  );
}

function members(rows: unknown[], status = 200) {
  return new Response(JSON.stringify({ data: { members: rows } }), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("useAttribution", () => {
  it("names a member by full name, else e-mail, from one read of /company/members", async () => {
    apiFetch.mockResolvedValue(
      members([
        { user_id: "u1", full_name: " Jonas Ek ", email: "jonas@example.se" },
        { user_id: "u2", full_name: "  ", email: "anna@example.se" },
        { user_id: "u3", full_name: null, email: "" },
        { full_name: "Utan Id" },
      ]),
    );
    const { result } = renderHook(() => useAttribution(), {
      wrapper: wrapper("c1"),
    });
    await waitFor(() =>
      expect(result.current.personName("u1")).toBe("Jonas Ek"),
    );
    expect(apiFetch).toHaveBeenCalledTimes(1);
    expect(apiFetch).toHaveBeenCalledWith("/company/members");
    expect(result.current.personName("u2")).toBe("anna@example.se");
    expect(result.current.personName("u3")).toBeNull();
    expect(result.current.personName(null)).toBeNull();
    expect(
      result.current.format({ actorType: "agent_chat", userId: "u1" }),
    ).toBe("Assistenten åt Jonas Ek");
  });

  it("leaves the person out when the read fails, and does not retry behind it", async () => {
    apiFetch.mockResolvedValue(members([], 500));
    const { result } = renderHook(() => useAttribution(), {
      wrapper: wrapper("c1"),
    });
    await waitFor(() => expect(apiFetch).toHaveBeenCalledTimes(1));
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(apiFetch).toHaveBeenCalledTimes(1);
    expect(
      result.current.format({ actorType: "agent_chat", userId: "u1" }),
    ).toBe("Assistenten");
  });

  it("does not read without an active company", async () => {
    const { result } = renderHook(() => useAttribution(), {
      wrapper: wrapper(null),
    });
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(apiFetch).not.toHaveBeenCalled();
    expect(result.current.personName("u1")).toBeNull();
    expect(result.current.words.system).toBe(sv.attribution.system);
  });
});
