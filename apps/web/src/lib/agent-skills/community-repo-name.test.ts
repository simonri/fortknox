import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { expect, it } from "vitest";
import { COMMUNITY_REPO } from "./community-repo-name";

it("names the repository the API reads and links to", () => {
  const api = readFileSync(
    resolve(
      __dirname,
      "../../../../../services/api/src/api/agent/skills/community_repo.py",
    ),
    "utf8",
  );
  expect(api.match(/^COMMUNITY_REPO: Final = "([^"]+)"$/m)?.[1]).toBe(
    COMMUNITY_REPO,
  );
});
