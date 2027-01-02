import { queryOptions } from "@tanstack/react-query";
import type { AiClient } from "@/lib/onboarding/ai-clients";
import {
  readAgents,
  readBody,
  readCatalog,
  readOptions,
  readUsage,
  readWorklist,
} from "./data";

/** SWR's defaults, which these pages rely on: a cached list can predate an item, and a draft is made in the user's AI. */
const FRESH = { staleTime: 0, refetchOnWindowFocus: true } as const;

/** The reads of the Skills pages, one entry per company: the list, a flow's page and an item's page share them. */
export const catalogQuery = (companyId: string) =>
  queryOptions({
    ...FRESH,
    queryKey: ["skills", companyId, "catalog"],
    queryFn: () => readCatalog("/skills"),
  });

export const agentsQuery = (companyId: string, client: AiClient) =>
  queryOptions({
    ...FRESH,
    queryKey: ["skills", companyId, "agents", client],
    queryFn: () => readAgents(`/agents?client=${client}`),
  });

export const optionsQuery = (companyId: string) =>
  queryOptions({
    ...FRESH,
    queryKey: ["skills", companyId, "knowledge-options"],
    queryFn: () => readOptions("/agents/knowledge"),
  });

export const worklistQuery = (companyId: string) =>
  queryOptions({
    ...FRESH,
    queryKey: ["skills", companyId, "worklist"],
    queryFn: () => readWorklist("/worklist/counts"),
  });

export const usageQuery = (companyId: string) =>
  queryOptions({
    ...FRESH,
    queryKey: ["skills", companyId, "usage"],
    queryFn: () => readUsage("/skills/usage"),
  });

export const bodyQuery = (companyId: string, slug: string) =>
  queryOptions({
    ...FRESH,
    queryKey: ["skills", companyId, "body", slug],
    queryFn: () => readBody(`/skills?slug=${encodeURIComponent(slug)}`),
  });
