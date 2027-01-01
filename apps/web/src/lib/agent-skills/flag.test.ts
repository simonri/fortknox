import { describe, expect, it } from "vitest";
import { isAgentItemPageEnabled, isOwnItemSegment } from "./flag";

// Port of src/lib/agent-skills/__tests__/flag.test.ts. The cases of the switches themselves (isAgentsPageEnabled, and
// which company each answers for) are services/api/src/api/tests/agent/test_company_skills.py.

const OWN_ID = "11111111-1111-4111-8111-111111111111";
const OWN_ITEM_SEGMENTS: readonly string[] = [
  "ny",
  `own-${OWN_ID}`,
  `egen.${OWN_ID}`,
];
const OTHER_SEGMENTS: readonly string[] = [
  "bookkeep",
  "kunskap.horizontal.swedish-vat",
  "analys.kassaprognos",
  "community.some-item",
  "av.someone",
  "nyhet",
  "egen",
  "own",
];
const EVERY_SEGMENT = [...OWN_ITEM_SEGMENTS, ...OTHER_SEGMENTS];

describe("isOwnItemSegment", () => {
  it("names the page that adds an item, an own flow and own knowledge or an own analysis", () => {
    for (const segment of OWN_ITEM_SEGMENTS)
      expect(isOwnItemSegment(segment), segment).toBe(true);
  });

  it("names no other page", () => {
    for (const segment of OTHER_SEGMENTS)
      expect(isOwnItemSegment(segment), segment).toBe(false);
  });
});

describe("isAgentItemPageEnabled", () => {
  const opened = (agentsEnabled: boolean, agentPictureEnabled?: boolean) =>
    EVERY_SEGMENT.filter((segment) =>
      isAgentItemPageEnabled({ agentsEnabled, agentPictureEnabled }, segment),
    );

  it("opens every page where the Agenter page is on, with or without the picture", () => {
    for (const picture of [true, false])
      expect(opened(true, picture)).toEqual(EVERY_SEGMENT);
  });

  it("opens an own item's pages, and no other, where only the picture is on", () => {
    expect(opened(false, true)).toEqual(OWN_ITEM_SEGMENTS);
  });

  it("opens no page where both are off", () => {
    expect(opened(false, false)).toEqual([]);
  });

  it("opens no page for a company neither switch names", () => {
    expect(opened(false)).toEqual([]);
  });
});
