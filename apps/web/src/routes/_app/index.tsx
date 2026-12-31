import { PageHeader } from "@fortknox/ui/components/page-header";
import { useSuspenseQuery } from "@tanstack/react-query";
import { createFileRoute } from "@tanstack/react-router";
import { Suspense } from "react";
import { useTranslations } from "use-intl";
import DashboardContent from "@/components/dashboard/DashboardContent";
import { HemDone } from "@/components/dashboard/HemDone";
import { HemFirstThingSection } from "@/components/dashboard/HemFirstThingSection";
import {
  HemChecklistSection,
  HemNoticesSection,
  HemPanesSection,
} from "@/components/dashboard/HemSections";
import {
  ChecklistSkeleton,
  PanesSkeleton,
} from "@/components/dashboard/HemSkeletons";
import { HEM_ACTION_SLOT_ID } from "@/components/dashboard/hem-slot";
import { parseHemView } from "@/components/dashboard/need-model";
import { ReplaceRoute } from "@/components/system/ReplaceRoute";
import { HelpPopover } from "@/components/ui/help-popover";
import { useCompany } from "@/contexts/CompanyContext";
import { isCompanyPicked } from "@/lib/company/company-picked";
import { pageRead } from "@/lib/navigation/page-read";
import { useSearchParams } from "@/lib/navigation/use-search-params";
import type { AiClient, AiConnection } from "@/lib/onboarding/ai-clients";
import type { InitialSetupState, MomsPeriod } from "@/types";

/** GET /hem's data (api.workspace.hem HemService.page). */
export type HemPageAnswer =
  | { redirect: string }
  | {
      redirect: null;
      initialSetup: InitialSetupState;
      setupOpen: boolean;
      vatRegistered: boolean;
      momsPeriod: MomsPeriod | null;
      hasSkatteverketConnected: boolean;
      aiConnection: AiConnection;
      firstTaskClient: AiClient | null;
      /** The person's Hem may open on the first-thing block. */
      firstThingEnabled: boolean;
    };

/**
 * Home route = Hem (concept scene 14): Att göra + Fortsätt. The KPI, revenue
 * and deadline widgets left the page (product direction).
 *
 * The page itself awaits only what the shell and the redirects need. The
 * notice line, the setup checklist and the Att göra + Fortsätt panes read
 * their own behind their own <Suspense> (components/dashboard/HemSections),
 * so they fill three blocks in as they land instead of holding the whole
 * page behind the slowest one.
 *
 * Port of Accounted's src/app/(dashboard)/page.tsx. Fortknox: the reads are GET /hem and one GET per section. The
 * redirects of a signed-out visitor, a user without a company and an invoicer are the layout's
 * (lib/dashboard/context.ts resolveDashboardShell), which mounts no page before it has made them. Every visit reads
 * again over the cached answer (pageRead), which is what RefreshWhenRestored did for a page the client router showed
 * from its cache.
 */
export const Route = createFileRoute("/_app/")({
  component: HemPage,
});

function HemPage() {
  const query = useSearchParams();
  const views = query.getAll("vy");
  const vy = parseHemView(views.length > 1 ? views : views[0]);
  const initialStep = query.get("steg");
  const { company } = useCompany();
  const companyId = company?.id ?? null;
  const tHem = useTranslations("hem");
  const { data: page } = useSuspenseQuery(
    pageRead<HemPageAnswer>(
      `/hem?company_picked=${isCompanyPicked()}`,
      companyId,
    ),
  );

  if (page.redirect !== null) return <ReplaceRoute to={page.redirect} />;
  const { aiConnection, setupOpen } = page;

  // The streamed sections: the notice line and the
  // setup checklist fill in behind their own Suspense boundaries.
  const notices = (
    <Suspense fallback={null}>
      <HemNoticesSection companyId={companyId} />
    </Suspense>
  );
  // A completed or dismissed setup renders no checklist (NewUserChecklist
  // returns null from its initial state), so the section is skipped outright:
  // otherwise every onboarded user saw a bordered skeleton box flash in and
  // collapse on each visit, and paid for nine count queries nobody reads.
  const checklist = setupOpen ? (
    <Suspense fallback={<ChecklistSkeleton />}>
      <HemChecklistSection
        companyId={companyId}
        initialSetup={page.initialSetup}
        hasMcpKey={aiConnection.connected}
        vatRegistered={page.vatRegistered}
        momsPeriod={page.momsPeriod}
      />
    </Suspense>
  ) : null;

  // Hem (Att göra V8): the notice line, then the streamed pane, which opens
  // with the date and the headline and carries Kom igång right under it.
  // Hem lists what needs the person; Börja and Gjort are views of the same
  // page (?vy=), so every count comes from one read.
  const hem = (
    <DashboardContent
      notices={vy === "hem" ? notices : null}
      panes={
        vy === "gjort" ? (
          <HemDone />
        ) : (
          <Suspense key={vy} fallback={<PanesSkeleton view={vy} />}>
            <HemPanesSection
              view={vy}
              initialStep={initialStep}
              afterHeadline={vy === "hem" ? checklist : null}
              companyId={companyId}
              setupOpen={setupOpen}
              hasSkatteverketConnected={page.hasSkatteverketConnected}
              aiConnection={aiConnection}
              firstTaskClient={page.firstTaskClient}
            />
          </Suspense>
        )
      }
    />
  );

  // The top bar: the view's title (the menu label), Hem as the parent of the
  // views under it, and the slot the view puts its one primary in.
  const title =
    vy === "borja"
      ? tHem("borja_title")
      : vy === "gjort"
        ? tHem("done_title")
        : tHem("title");

  return (
    <>
      <PageHeader
        title={title}
        parent={
          vy === "borja" ? { label: tHem("title"), href: "/" } : undefined
        }
        help={
          vy === "hem" ? <HelpPopover>{tHem("help")}</HelpPopover> : undefined
        }
        action={
          vy === "gjort" ? undefined : (
            <div
              id={HEM_ACTION_SLOT_ID}
              className="flex items-center justify-end"
            />
          )
        }
      />
      {vy === "hem" && page.firstThingEnabled && companyId ? (
        <HemFirstThingSection
          companyId={companyId}
          notices={notices}
          hem={hem}
          clients={aiConnection.clients}
        />
      ) : (
        hem
      )}
    </>
  );
}
