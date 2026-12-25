"use client";

// Port of Accounted's src/components/supplier-invoices/use-attest-policy-on.ts (purchasing.web.05).
// Fortknox: the browser's read of company_attest_policies.enabled is GET /supplier-invoices/attest-policy, and SWR is useQuery.

import { useQuery } from "@tanstack/react-query";
import { useCompanyOptional } from "@/contexts/CompanyContext";
import { apiFetch } from "@/lib/extensions/api-fetch";

async function fetchAttestPolicyOn(): Promise<boolean> {
  const res = await apiFetch("/supplier-invoices/attest-policy");
  if (!res.ok) throw new Error(`Attest policy read failed: ${res.status}`);
  const body = (await res.json()) as {
    data: { policy: { enabled: boolean } };
  };
  return body.data.policy.enabled === true;
}

/**
 * Whether the active company has its attest policy on
 * (company_attest_policies.enabled): the half of
 * companyAttestsSupplierInvoices (lib/supplier-invoices/lifecycle.ts) the
 * accounting method does not answer. The supplier invoice list, the invoice
 * page and the supplier page read it to decide whether attest is a step.
 *
 * Undefined while it loads, which the rule reads as off: almost every
 * company has no policy, so their pages show the payment step from the
 * start. A failed read answers true, the attest step as it was before the
 * policy decided it; the server holds the policy's own gate either way
 * (attest_required in the payment paths).
 */
export function useAttestPolicyOn(): boolean | undefined {
  const companyId = useCompanyOptional()?.company?.id ?? null;
  const { data, error } = useQuery({
    queryKey: ["company_attest_policy_on", companyId],
    queryFn: fetchAttestPolicyOn,
    enabled: companyId !== null,
    // SWR's defaults: the error on the first failure, a re-read on focus and on every mount.
    retry: false,
    refetchOnWindowFocus: true,
    staleTime: 0,
  });
  if (error) return true;
  return data;
}
