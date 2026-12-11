import { useQuery } from "@tanstack/react-query";
import { createFileRoute } from "@tanstack/react-router";
import { SettingsLoadingSkeleton } from "@/components/settings/SettingsLoadingSkeleton";
import {
  type CompanyDataChoices,
  DataSharingSettingsContent,
} from "@/components/settings/sections/DataSharingSettingsContent";
import { useCompany } from "@/contexts/CompanyContext";
import { apiFetch } from "@/lib/extensions/api-fetch";

/**
 * Kopplingar → Datadelning och AI: the company's AI switch and what it
 * lets us do with its data (lib/legal/data-choices.ts). Read on the server so
 * the switches render in their real state; a failed read renders the retry
 * state rather than a guess.
 *
 * Fortknox: readCompanyDataChoices is GET /settings/data-sharing, read before the content renders; a failed read
 * hands it null. redirectInvoicerOffPage waits for auth's invoicer page guard (FOLLOWUPS).
 */
export const Route = createFileRoute("/_app/settings/data-sharing")({
  component: DataSharingSettingsPage,
});

function DataSharingSettingsPage() {
  const { company } = useCompany();
  const companyId = company?.id ?? null;
  const { data, isPending } = useQuery({
    queryKey: ["settings", "data-sharing", companyId],
    queryFn: async (): Promise<CompanyDataChoices | null> => {
      const res = await apiFetch("/settings/data-sharing", {
        cache: "no-store",
      });
      if (!res.ok) return null;
      return ((await res.json()) as { data: CompanyDataChoices }).data;
    },
    enabled: companyId !== null,
    staleTime: 0,
    retry: false,
  });

  if (companyId !== null && isPending) return <SettingsLoadingSkeleton />;
  // A retried read remounts the content with the choices it brought.
  return (
    <DataSharingSettingsContent
      key={data ? "read" : "failed"}
      initialChoices={data ?? null}
    />
  );
}
