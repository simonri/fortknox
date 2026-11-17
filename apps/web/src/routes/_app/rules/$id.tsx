// Port of Accounted's src/app/(dashboard)/rules/[id]/page.tsx: one rule, by id from the URL.

import { createFileRoute } from "@tanstack/react-router";
import RuleDetail from "@/components/rules/RuleDetail";

export const Route = createFileRoute("/_app/rules/$id")({
  component: RulePage,
});

function RulePage() {
  const { id } = Route.useParams();
  return <RuleDetail id={id} />;
}
