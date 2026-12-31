// Port of Accounted's src/app/(dashboard)/hem-first-thing-section.tsx.

import { useQuery } from "@tanstack/react-query";
import type { ReactNode } from "react";
import DashboardContent from "@/components/dashboard/DashboardContent";
import { PanesSkeleton } from "@/components/dashboard/HemSkeletons";
import { dynamic } from "@/lib/dynamic";
import { ENABLED_EXTENSION_IDS } from "@/lib/extensions/enabled-extensions";
import { pageRead } from "@/lib/navigation/page-read";
import type { AiClient } from "@/lib/onboarding/ai-clients";
import type {
  FirstThingKind,
  FirstThingLead,
} from "@/lib/onboarding/first-thing";
import type { WalkQuestion } from "@/lib/onboarding/question-first";
import type { AiTask } from "@/lib/worklist/ai-task";

// Loaded only where the block shows, so Hem's module graph is the same for everyone else.
const HemFirstThing = dynamic(() =>
  import("@/components/dashboard/HemFirstThing").then((m) => m.HemFirstThing),
);
const HemQuestionFirst = dynamic(() =>
  import("@/components/dashboard/HemQuestionFirst").then(
    (m) => m.HemQuestionFirst,
  ),
);

/** GET /hem/first-thing's data (api.workspace.hem HemService.first_thing). */
export type HemFirstThingAnswer =
  | { view: "hem" }
  | { view: "questions"; questions: WalkQuestion[] }
  | {
      view: "first_thing";
      kind: FirstThingKind;
      lead: FirstThingLead;
      after: AiTask[];
      clients: AiClient[];
      inboxHref: string | null;
      proposals: number;
      readingAnswers: boolean;
    };

/**
 * Hem for a person in the first-thing rollout: a new company opens on one
 * named first thing (HemFirstThing) under the notice line, after the open
 * questions when the company has the question list (HemQuestionFirst); every
 * other case, and a person who closed the block, gets `hem`, the usual Hem
 * the page built. Which it is, the API decides.
 *
 * Every visit waits for its own answer: the question walk keeps the questions
 * it started with, so a remembered answer would walk questions already
 * answered. A refresh keeps the walk and hands it the new answer.
 */
export function HemFirstThingSection({
  companyId,
  notices,
  hem,
  clients,
}: {
  companyId: string;
  notices: ReactNode;
  /** Hem as it is without the rollout. */
  hem: ReactNode;
  /** The AI clients this person has connected, to any company. */
  clients: AiClient[];
}) {
  const { data } = useQuery({
    ...pageRead<HemFirstThingAnswer>(
      `/hem/first-thing?ai_client_connected=${clients.length > 0}`,
      companyId,
    ),
    gcTime: 0,
    throwOnError: (_error, query) => query.state.data === undefined,
  });

  if (!data) return <PanesSkeleton view="hem" />;
  if (data.view === "hem") return hem;
  return (
    <DashboardContent
      notices={notices}
      panes={
        data.view === "questions" ? (
          <HemQuestionFirst questions={data.questions} companyId={companyId} />
        ) : (
          <HemFirstThing
            kind={data.kind}
            lead={data.lead}
            after={data.after}
            clients={data.clients}
            bankHref={
              ENABLED_EXTENSION_IDS.has("enable-banking")
                ? "/import?mode=psd2"
                : "/import?mode=bank"
            }
            bankFileHref="/import?mode=bank"
            inboxHref={data.inboxHref}
            companyId={companyId}
            proposals={data.proposals}
            readingAnswers={data.readingAnswers}
          />
        )
      }
    />
  );
}
