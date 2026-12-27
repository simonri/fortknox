import { describe, expect, it } from "vitest";
import {
  AUDITOR_SIGNER_ROLES,
  BOARD_SIGNER_ROLES,
  isAuditorRole,
} from "./workflow-schemas";

describe("isAuditorRole", () => {
  it.each([...AUDITOR_SIGNER_ROLES, "  huvudansvarig   REVISOR "])(
    "%j is a revisor's role",
    (role) => {
      expect(isAuditorRole(role)).toBe(true);
    },
  );

  it.each([...BOARD_SIGNER_ROLES, "Revisor", "", null, undefined])(
    "%j is not",
    (role) => {
      expect(isAuditorRole(role)).toBe(false);
    },
  );
});
