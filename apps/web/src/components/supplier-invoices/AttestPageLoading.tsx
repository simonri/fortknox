import { Skeleton } from "@fortknox/ui/components/skeleton";
import { StandalonePage } from "@/components/standalone/StandalonePage";

/** An attest mail's page while its link is read: the sender row, the heading, the rows and the primary. */
export function AttestPageLoading() {
  return (
    <StandalonePage width="link" brand={false} busy>
      <Skeleton className="h-7 w-48" />
      <Skeleton className="mt-9 h-7 w-64" />
      <div className="mt-5 space-y-3">
        <Skeleton className="h-4 w-full" />
        <Skeleton className="h-4 w-full" />
        <Skeleton className="h-4 w-full" />
      </div>
      <Skeleton className="mt-5 h-11 w-full" />
    </StandalonePage>
  );
}
