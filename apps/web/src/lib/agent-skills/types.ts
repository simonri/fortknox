import type { Creator } from "@/lib/attribution/person-names";
import type { AgentConnection } from "./agents";
import type { RegistrySkillId } from "./registry";

/**
 * What the agent instructions' routes answer (GET /skills, /skills/usage, /agents, /agents/knowledge, /community/submissions), as the Skills pages
 * read it. The shapes of Accounted's src/lib/agent-skills/{types,catalog,community,usage,agent-bundle,knowledge-choices,community-review}.ts;
 * the code of those files is api.agent.skills.
 */

export type SkillTier =
  | "workflow"
  | "horizontal"
  | "vertical"
  | "modifier"
  | "community"
  | "own";

/** What the catalog tells the page about a community item. */
export interface CommunityMeta {
  kind: "workflow" | "rules" | "analysis";
  /** The author_handle chosen at submission. */
  author: string;
  /** How many of this author's items are published. */
  author_shared: number;
  /** The author shared from an accounting firm (a byrå team). */
  author_verified: boolean;
  votes: number;
  /** The current user voted. */
  voted: boolean;
  reviewed_at: string | null;
  /** Companies that loaded it (mcp.skill_loaded) while event_log keeps skill loads. */
  used_by: number | null;
  /** Industries the author named (vertical ids without the prefix): where the catalogue files it. */
  industries: string[];
}

/** One item of GET /skills. Its text is read on its own (GET /skills?slug=). */
export interface SkillSummary {
  version?: number;
  reviewedAt?: string | null;
  source?: "accounted" | "community" | "own";
  /** For own items: a flow, knowledge or an analysis. */
  itemKind?: "workflow" | "rules" | "analysis";
  /** For own items: who saved it (never an e-mail). */
  createdBy?: Creator | null;
  slug: string;
  name: string;
  summary: string;
  description?: string;
  tags: string[];
  tier: SkillTier;
  active: boolean;
  installations: Array<{ installation_id: string; scope: "company" | "team" }>;
  shareStatus?: "private" | "submitted" | "published";
  /** A published own item: its public page. */
  publishedUrl?: string | null;
  /** A shared own item that was sent back, and why. */
  reviewNote?: string | null;
  /** Saved by an AI, waiting for a person to add it on the Skills page. */
  draft?: boolean;
  /** Set on every community item. */
  community?: CommunityMeta;
}

/** How often each skill was run, and when last. */
export type SkillUsage = Record<string, { count: number; last_at: string }>;

export type ConnectionStatus = "connected" | "missing" | "in_ai" | "unknown";

export interface AgentConnectionState {
  kind: AgentConnection;
  status: ConnectionStatus;
  /** Where to fix a missing connection of the product's own. */
  settings_href?: string;
}

export interface KnowledgeMeta {
  id: string;
  tier: string;
  /** `default`: the agent ships with it; `added`: the company chose it. */
  source: "default" | "added";
  title: string;
  summary: string;
  version: number | null;
  reviewed_at: string | null;
}

/** One section of an industry or company-form pack (a reference child atom). */
export interface IndustrySectionMeta {
  id: string;
  title: string;
  /** The pack it belongs to, e.g. vertical/konsult-it. */
  parent_id: string;
}

export interface AgentOverview {
  id: RegistrySkillId;
  workflow: { slug: string; version: number | null };
  /** How many of the company facts this agent reads are known for the company. */
  facts_known: number;
  knowledge: KnowledgeMeta[];
  references: Array<{ id: string; title: string }>;
  company: Array<{ id: string; title: string; tier: "vertical" | "modifier" }>;
  /** The company's pack sections tagged with this agent's areas: inlined when it starts. */
  industry_sections: IndustrySectionMeta[];
  connections: AgentConnectionState[];
  /** Defaults the company took away, so the page can offer them back. */
  removed: string[];
}

export interface AgentsOverview {
  agents: AgentOverview[];
  /** Confirmed company facts the agent sees in its briefing. */
  facts: number;
  /** Running agreements read from the company's documents. */
  agreements: number;
  /** What agents remember about the company (remember_fact). */
  remembered: number;
  /** Documents an agent can search and read. */
  documents: number;
  /** What the company chose for its own agents, keyed by own/<id>. */
  own_knowledge: Record<string, KnowledgeMeta[]>;
  /** What an own agent the company has not adjusted carries (OWN_AGENT_KNOWLEDGE). */
  own_default: KnowledgeMeta[];
}

export interface KnowledgeOption {
  /** A registry pack's id, or `own/<company_skills.id>` for the company's own knowledge. */
  id: string;
  tier: "horizontal" | "vertical" | "modifier" | "community" | "own";
  title: string;
  summary: string;
  version: number | null;
  reviewed_at: string | null;
}

export type KnowledgeAction = "add" | "remove" | "reset";

/** What the privacy screen found in a text on its way to being public: a flag for the reviewer, who decides. */
export interface PrivacyFinding {
  kind: "personnummer" | "orgnummer" | "bank" | "email" | "phone";
  sample: string;
}

/** A shared own item waiting for review (GET /community/submissions). */
export interface ReviewSubmission {
  id: string;
  title: string;
  description: string;
  kind: CommunityMeta["kind"];
  author: string;
  submitted_at: string | null;
  slug: string;
  skill_md: string;
  /** GitHub's editor with the file filled in; null when too long for a URL (copy it instead). */
  github_url: string | null;
  privacy: PrivacyFinding[];
}

/** A merged text no reviewer has approved yet. */
export interface PendingItem {
  slug: string;
  title: string;
  description: string;
  kind: CommunityMeta["kind"];
  author: string;
  body: string;
  /** The fingerprint the reviewer approves: the page sends it back, so a text that changed since cannot be approved blind. */
  sha: string;
  source: string;
  privacy: PrivacyFinding[];
}

/** A text its author withdrew that is still in the repository. */
export interface WithdrawnItem {
  slug: string;
  title: string;
  withdrawn_at: string;
  /** The folder on GitHub, to delete. */
  source: string;
}
