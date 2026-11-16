import { PageHeader } from "@fortknox/ui/components/page-header";
import { Skeleton } from "@fortknox/ui/components/skeleton";
import { createFileRoute, Outlet, useRouter } from "@tanstack/react-router";
import { useEffect } from "react";
import { useTranslations } from "use-intl";
import { ActiveCompanyBadge } from "@/components/settings/ActiveCompanyBadge";
import { SettingsLoadingSkeleton } from "@/components/settings/SettingsLoadingSkeleton";
import { SettingsShell } from "@/components/settings/SettingsShell";
import { useSearchParams } from "@/lib/navigation/use-search-params";

/**
 * The settings layout (Accounted's src/app/(dashboard)/settings/layout.tsx) with its loading.tsx as the route's
 * pendingComponent (PLAN 4.7).
 */
export const Route = createFileRoute("/_app/settings")({
  component: SettingsLayout,
  pendingComponent: SettingsLoading,
});

const TAB_TO_ROUTE: Record<string, string> = {
  company: "/settings/company",
  invoicing: "/settings/invoicing",
  payments: "/import?mode=stripe",
  bookkeeping: "/settings/bookkeeping",
  tax: "/settings/tax",
  team: "/settings/team",
  banking: "/settings/banking",
  templates: "/settings/templates",
  "agent-memory": "/settings/assistant",
  assistant: "/settings/assistant",
  members: "/settings/members",
  security: "/settings/security",
  account: "/settings/account",
  api: "/settings/api",
};

function SettingsLayout() {
  const searchParams = useSearchParams();
  const router = useRouter();
  const t = useTranslations("settings_nav");

  // Handle legacy ?tab= URLs
  useEffect(() => {
    const tab = searchParams.get("tab");
    if (tab && Object.hasOwn(TAB_TO_ROUTE, tab)) {
      router.history.replace(TAB_TO_ROUTE[tab]);
    }
  }, [searchParams, router]);

  return (
    <div className="space-y-8">
      <PageHeader title={t("aria_label")} action={<ActiveCompanyBadge />} />
      <SettingsShell>
        <Outlet />
      </SettingsShell>
    </div>
  );
}

function SettingsLoading() {
  return (
    <div className="space-y-8">
      <PageHeader title={<Skeleton className="h-4 w-44" />} />
      <div className="grid gap-8 md:grid-cols-[220px_1fr]">
        <aside className="hidden space-y-2 md:block">
          {[1, 2, 3, 4, 5, 6, 7, 8].map((i) => (
            <Skeleton key={i} className="h-8 w-full" />
          ))}
        </aside>
        <div className="min-w-0">
          <SettingsLoadingSkeleton />
        </div>
      </div>
    </div>
  );
}
