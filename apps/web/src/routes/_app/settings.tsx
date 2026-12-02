import { PageHeader } from "@fortknox/ui/components/page-header";
import { Skeleton } from "@fortknox/ui/components/skeleton";
import { createFileRoute, Outlet } from "@tanstack/react-router";
import { SettingsLoadingSkeleton } from "@/components/settings/SettingsLoadingSkeleton";
import { SettingsShell } from "@/components/settings/SettingsShell";
import { SettingsTopBarProvider } from "@/components/settings/SettingsTopBar";

/**
 * The settings layout (Accounted's src/app/(dashboard)/settings/layout.tsx) with its loading.tsx as the route's
 * pendingComponent (PLAN 4.7).
 */
export const Route = createFileRoute("/_app/settings")({
  component: SettingsLayout,
  pendingComponent: SettingsLoading,
});

function SettingsLayout() {
  return (
    <div className="space-y-8">
      {/* The top bar names the section (SettingsTopBar.tsx); the section hands it its help and action. */}
      <SettingsTopBarProvider>
        <SettingsShell>
          <Outlet />
        </SettingsShell>
      </SettingsTopBarProvider>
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
