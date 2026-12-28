import { PageHeader } from "@fortknox/ui/components/page-header";
import { Skeleton } from "@fortknox/ui/components/skeleton";

/** The /budget route's pending state (src/app/(dashboard)/budget/loading.tsx). */
export function BudgetLoading() {
  return (
    <div className="space-y-8">
      <PageHeader
        title={<Skeleton className="h-4 w-24" />}
        action={<Skeleton className="h-8 w-44 rounded-md" />}
      />
      <div className="space-y-4">
        <Skeleton className="h-8 w-80 rounded-md" />
        <Skeleton className="h-64 w-full" />
      </div>
    </div>
  );
}
