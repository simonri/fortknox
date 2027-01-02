import { queryOptions, useQuery } from "@tanstack/react-query";
import { createFileRoute, notFound } from "@tanstack/react-router";
import { ReviewQueue } from "@/components/skills/ReviewQueue";
import { useDashboardContext } from "@/lib/dashboard/use-dashboard-context";
import { apiFetch } from "@/lib/extensions/api-fetch";
import { PAGE_READ } from "@/lib/navigation/app-router";

/**
 * /skills/granskning: Accounted's review of shared instructions. Reviewers
 * only (COMMUNITY_REVIEWER_USER_IDS), and only with MFA in the session (CASA
 * 3.3.1, api.agent.skills.reviewers): without it the page says how to
 * turn it on instead of showing the queue, whose routes refuse with 403.
 *
 * Port of Accounted's src/app/(dashboard)/skills/granskning/page.tsx. Who reviews, and whether the session has MFA, is
 * the API's answer: the page asks the queue's own route, which refuses by the same two checks.
 */
export const Route = createFileRoute("/_app/skills/granskning")({
  component: CommunityReviewPage,
});

type ReviewAccess = "open" | "mfa_required" | "not_reviewer";

const REVIEW_PATH = "/community/submissions";

/** Any other refusal throws: the page never shows the queue to someone the API has not called a reviewer. */
async function readReviewAccess(): Promise<ReviewAccess> {
  const res = await apiFetch(REVIEW_PATH, { cache: "no-store" });
  if (res.ok) return "open";
  if (res.status === 404) return "not_reviewer";
  if (res.status === 403) {
    const body = (await res.json()) as { error?: { code?: string } };
    if (body.error?.code === "REVIEWER_MFA_REQUIRED") return "mfa_required";
  }
  throw new Error(`GET ${REVIEW_PATH} answered ${res.status}`);
}

const reviewAccessQuery = (userId: string | undefined) =>
  queryOptions({
    queryKey: [PAGE_READ, userId, REVIEW_PATH, "access"],
    queryFn: readReviewAccess,
    enabled: userId !== undefined,
    gcTime: 0,
    staleTime: 0,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });

function CommunityReviewPage() {
  const context = useDashboardContext();
  const { data: access, error } = useQuery(reviewAccessQuery(context?.user.id));
  if (error) throw error;
  if (!access) return null;
  if (access === "not_reviewer") throw notFound();
  return <ReviewQueue mfaRequired={access === "mfa_required"} />;
}
