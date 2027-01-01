/**
 * Oracle for agent.api.02 (part 2): the workflow skills as the server ships them, a shared instruction written out as a
 * SKILL.md and read back, and the one-argument text helpers. Recorded by record_agent_api02.py.
 */

import { AGENTS } from "@/lib/agent-skills/agents";
import { toSummary } from "@/lib/agent-skills/atoms";
import {
  communitySlug,
  detectConnections,
  githubNewFileUrl,
  parseCommunitySkillMd,
  privacyFindings,
  publicBody,
  toCommunitySkillMd,
} from "@/lib/agent-skills/community-repo";
import { workflowSkills } from "@/lib/agent-skills/workflows";
import { kvittojaktenSkills } from "@/lib/agent-skills/workflows/kvittojakten";

export const skills = (which: string) =>
  which === "workflow" ? workflowSkills : kvittojaktenSkills;

/** As pairs: the order of the agents and of their lists is part of the value. */
export const agents = () =>
  Object.entries(AGENTS).map(([id, def]) => [id, def]);

export const repoText = (text: string) => ({
  slug: communitySlug(text),
  body: publicBody(text),
  connections: detectConnections(text),
  privacy: privacyFindings(text),
  url: githubNewFileUrl("x", text),
  summary: toSummary(text),
  short: toSummary(text, 40),
});

export const written = (title: string, description: string, body: string) => {
  const text = toCommunitySkillMd({
    slug: "en-rutin",
    title,
    description,
    kind: "rules",
    author: "anna",
    body,
    submissionId: "00000000-0000-4000-8000-000000000001",
  });
  return { text, parsed: parseCommunitySkillMd("en-rutin", text) };
};

export const parsed = (slug: string, text: string) =>
  parseCommunitySkillMd(slug, text);
