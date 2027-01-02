import { PageHeader } from "@fortknox/ui/components/page-header";
import { Skeleton } from "@fortknox/ui/components/skeleton";

/**
 * Accounted's src/app/(dashboard)/pending/loading.tsx: the pendingComponent of /pending (PLAN 4.7).
 */
export function PendingLoading() {
  return (
    <div className="space-y-8">
      {/* Title (24px) + conditional "Godkänn alla" action (pill) */}
      <PageHeader
        title={<Skeleton className="h-4 w-40" />}
        action={<Skeleton className="h-8 w-36 rounded-md" />}
      />

      {/* Toolbar: segmented tabs + source picker */}
      <div className="flex flex-wrap items-center gap-2">
        <Skeleton className="h-8 w-44 rounded-md" />
        <Skeleton className="h-8 w-28 rounded-md" />
      </div>

      {/* Hairline operation rows (kicker, title, approve/reject pills),
          the shape the list renders: no boxed cards. */}
      <div>
        {[1, 2, 3, 4].map((i) => (
          <div
            key={i}
            className="flex items-start gap-3 border-b-hairline px-1 py-4"
          >
            <Skeleton className="h-7 w-7 shrink-0 rounded-full" />
            <div className="flex-1 space-y-2">
              <Skeleton className="h-3 w-40" />
              <Skeleton className="h-4 w-64" />
              <div className="flex items-center gap-2 pt-1">
                <Skeleton className="h-6 w-24 rounded-md" />
                <Skeleton className="h-6 w-20 rounded-md" />
              </div>
            </div>
          </div>
        ))}
      </div>
    </div>
  );
}
